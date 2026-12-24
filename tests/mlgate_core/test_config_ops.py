"""Tests for ``mlgate_core.usecases.config_ops``."""

import pytest

from mlgate_core.errors import PermissionDeniedError, ValidationError
from mlgate_core.ports import Registry
from mlgate_core.types import Actor, CoreConfig
from mlgate_core.usecases.config_ops import list_config, reset_config, set_config
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeNotifier,
    make_node,
    seed_machines_config,
)


class TestConfigOpsUseCases:
    async def test_set_list_reset_and_scope_precedence(
        self,
        registry: Registry,
        notifier: FakeNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        seed_machines_config(registry)
        registry.upsert_node(make_node("gpu-01"))
        admin = Actor(
            "d-admin", has_user_role=True, has_admin_role=True, username="gopadmin"
        )
        user = Actor("d-user", has_user_role=True, has_admin_role=False)

        with pytest.raises(PermissionDeniedError):
            await set_config(
                user,
                "vm.max_per_user",
                "3",
                "*",
                registry=registry,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        res_global = await set_config(
            admin,
            "request.max_duration",
            "10d",
            "*",
            registry=registry,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_global.old_value == "14d"
        assert res_global.new_value == "10d"
        assert any(
            n.destination == "channel:admin" and n.kind == "config_changed"
            for n in notifier.sent
        )

        await set_config(
            admin,
            "request.max_duration",
            "7d",
            "flavor:4090-1",
            registry=registry,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        await set_config(
            admin,
            "request.max_duration",
            "3d",
            "node:gpu-01",
            registry=registry,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # Node scope resolves node override
        listed_node = await list_config(admin, "gpu-01", registry=registry)
        by_key_node = {i.key: i for i in listed_node.items}
        assert by_key_node["request.max_duration"].value == "3d"
        assert by_key_node["request.max_duration"].source_scope == "node:gpu-01"

        # Flavor scope resolves flavor override
        listed_flavor = await list_config(admin, "4090-1", registry=registry)
        by_key_flavor = {i.key: i for i in listed_flavor.items}
        assert by_key_flavor["request.max_duration"].value == "7d"
        assert by_key_flavor["request.max_duration"].source_scope == "flavor:4090-1"

        # Reject min > default across scopes
        with pytest.raises(ValidationError):
            await set_config(
                admin,
                "request.min_duration",
                "2d",
                "*",
                registry=registry,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Reject disallowing flavor scope on global-only key
        with pytest.raises(ValidationError):
            await set_config(
                admin,
                "vm.max_per_user",
                "10",
                "flavor:4090-1",
                registry=registry,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Reset node override falls back to global ("10d")
        reset_res = await reset_config(
            admin,
            "request.max_duration",
            "node:gpu-01",
            registry=registry,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert reset_res.previous_value == "3d"
        assert reset_res.effective_value == "10d"
