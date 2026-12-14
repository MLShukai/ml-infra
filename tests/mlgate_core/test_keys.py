"""Tests for ``mlgate_core.usecases.keys``."""

import pytest

from mlgate_core.errors import ValidationError
from mlgate_core.types import Actor
from mlgate_core.usecases.keys import add_keys, list_keys, remove_key
from mlgate_core.usecases.users import register
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeKeyInspector,
    FakeMachineAgent,
    FakeNasManager,
    FakeTailscaleClient,
    InMemoryRegistry,
    MemoryNotifier,
    make_machine,
)


class TestKeysUseCases:
    async def test_add_list_remove_keys_and_unreachable_machine_flag(
        self,
        registry: InMemoryRegistry,
        key_inspector: FakeKeyInspector,
        nas: FakeNasManager,
        tailscale: FakeTailscaleClient,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
    ):
        registry.upsert_machine(make_machine("gpu-a"))
        registry.upsert_machine(make_machine("gpu-b", ts_device_id="dev-2"))
        actor = Actor("d-alice", has_user_role=True, has_admin_role=False)

        reg = await register(
            actor,
            "alice",
            "ssh-ed25519 AAAAC3NzaInitialKey1 initial",
            "alice@example.com",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
        )
        registry.upsert_account(
            user_id=reg.user.id,
            machine="gpu-a",
            state="active",
            keys_synced=True,
            ts_invite_id=None,
            created_at=clock.now(),
        )
        registry.upsert_account(
            user_id=reg.user.id,
            machine="gpu-b",
            state="active",
            keys_synced=True,
            ts_invite_id=None,
            created_at=clock.now(),
        )

        # Cannot remove last key
        with pytest.raises(ValidationError) as exc:
            await remove_key(
                actor,
                "initial",
                registry=registry,
                machine_agent=machine_agent,
                clock=clock,
            )
        assert "最後の 1 本" in str(exc.value)

        # Make gpu-b unreachable on keys_set
        machine_agent.fail_methods.add(("keys_set", "gpu-b"))

        add_res = await add_keys(
            actor,
            (
                "ssh-ed25519 AAAAC3NzaInitialKey1 dup\n"
                "ssh-ed25519 AAAAC3NzaSecondKey22 second\n"
                'from="10.0.0.1" ssh-ed25519 AAAAC3bad\n'
            ),
            registry=registry,
            key_inspector=key_inspector,
            machine_agent=machine_agent,
            clock=clock,
        )
        assert add_res.added_count == 1
        assert add_res.key_results[0].ok is False
        assert "重複" in (add_res.key_results[0].error or "") or "すでに" in (
            add_res.key_results[0].error or ""
        )
        assert add_res.key_results[1].ok is True
        assert add_res.key_results[2].ok is False

        assert registry.get_account(reg.user.id, "gpu-a").keys_synced is True  # type: ignore[union-attr]
        assert registry.get_account(reg.user.id, "gpu-b").keys_synced is False  # type: ignore[union-attr]

        listed = await list_keys(actor, registry=registry, machine_agent=machine_agent)
        assert len(listed.keys) == 2

        machine_agent.fail_methods.clear()
        rem_res = await remove_key(
            actor,
            "second",
            registry=registry,
            machine_agent=machine_agent,
            clock=clock,
        )
        assert rem_res.removed_key.comment == "second"
        assert (
            len(
                (
                    await list_keys(
                        actor, registry=registry, machine_agent=machine_agent
                    )
                ).keys
            )
            == 1
        )
