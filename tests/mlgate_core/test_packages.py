"""Tests for ``mlgate_core.usecases.packages``."""

import pytest

from mlgate_core.errors import ConflictError, PermissionDeniedError, ValidationError
from mlgate_core.types import Actor, BasePackages, CoreConfig
from mlgate_core.usecases.packages import (
    add_package,
    approve_package,
    list_packages,
    reject_package,
    remove_package,
    request_package,
)
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeMachineAgent,
    InMemoryRegistry,
    MemoryNotifier,
    make_machine,
)


class TestPackagesUseCases:
    def _seed_users_and_machines(
        self, registry: InMemoryRegistry, clock: FakeClock
    ) -> tuple[Actor, Actor, Actor]:
        now = clock.now()
        registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now,
        )
        registry.create_user(
            discord_id="d-bob",
            username="bob",
            uid=20001,
            ts_email="bob@example.com",
            is_admin=False,
            created_at=now,
        )
        registry.create_user(
            discord_id="d-admin",
            username="gopadmin",
            uid=20002,
            ts_email="admin@example.com",
            is_admin=True,
            created_at=now,
        )
        registry.upsert_machine(make_machine("gpu-a", sort_order=1))
        registry.upsert_machine(make_machine("gpu-b", sort_order=2))
        return (
            Actor("d-alice", has_user_role=True, has_admin_role=False),
            Actor("d-bob", has_user_role=True, has_admin_role=False),
            Actor("d-admin", has_user_role=True, has_admin_role=True),
        )

    async def test_request_merge_approve_and_failed_alert(
        self,
        registry: InMemoryRegistry,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
        base_packages: BasePackages,
        core_config: CoreConfig,
    ):
        alice, bob, admin = self._seed_users_and_machines(registry, clock)

        # Reject missing or base packages
        with pytest.raises(ValidationError):
            await request_package(
                alice,
                "nonexistent-pkg",
                registry=registry,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
            )
        with pytest.raises(ConflictError):
            await request_package(
                alice,
                "tmux",
                registry=registry,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
            )

        req1 = await request_package(
            alice,
            "ripgrep",
            "all",
            "fast grep",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req1.merged_with_existing is False
        assert req1.package.admin_message_id == "msg-1"

        # Second requester merges into same pending request
        req2 = await request_package(
            bob,
            "ripgrep",
            "all",
            "me too",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert req2.merged_with_existing is True
        assert registry.list_package_requesters(req1.package.id) == [1, 2]

        # Simulate install failure on gpu-b -> triggers #ml-alerts
        machine_agent.pkg_apply_failures[("gpu-b", "ripgrep")] = "apt error"
        notifier.sent.clear()
        dec = await approve_package(
            admin,
            req1.package.id,
            base_packages=base_packages,
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert dec.approved is True
        assert len(notifier.edited) == 1
        assert any(
            n.destination == "channel:alerts" and n.kind == "package_failed"
            for n in notifier.sent
        )
        assert any(n.destination == "dm:d-alice" for n in notifier.sent)
        assert any(n.destination == "dm:d-bob" for n in notifier.sent)

        listed = await list_packages(
            alice, registry=registry, machine_agent=machine_agent
        )
        assert len(listed.items) == 1
        assert set(listed.items[0].requester_usernames) == {"alice", "bob"}

    async def test_reject_add_and_safe_remove(
        self,
        registry: InMemoryRegistry,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
        base_packages: BasePackages,
        core_config: CoreConfig,
    ):
        alice, _, admin = self._seed_users_and_machines(registry, clock)

        req = await request_package(
            alice,
            "htop-extra",
            "gpu-a",
            "monitor",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        rej = await reject_package(
            admin,
            req.package.id,
            "not needed",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert rej.approved is False
        assert rej.package.reject_reason == "not needed"

        add_res = await add_package(
            admin,
            "ripgrep",
            "all",
            base_packages=base_packages,
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert add_res.package.state == "approved"

        # Blocked removal aborts without mutating state
        machine_agent.pkg_remove_blocked["ripgrep"] = ("tmux",)
        with pytest.raises(ConflictError) as exc:
            await remove_package(
                admin,
                "ripgrep",
                base_packages=base_packages,
                registry=registry,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        assert "tmux" in str(exc.value)
        assert registry.get_live_package_by_name("ripgrep") is not None

        # Safe partial removal narrows target
        machine_agent.pkg_remove_blocked.clear()
        rem_res = await remove_package(
            admin,
            "ripgrep",
            "gpu-b",
            base_packages=base_packages,
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert rem_res.full_removal is False
        assert rem_res.package.target == "gpu-a"

        # list_packages syncs admin flag and rejects pending-deletion admin
        registry.update_user_admin(3, False)
        await list_packages(admin, registry=registry, machine_agent=machine_agent)
        assert registry.get_user_by_id(3).is_admin is True  # type: ignore[union-attr]

        registry.schedule_user_deletion(3, clock.now())
        with pytest.raises(PermissionDeniedError):
            await list_packages(admin, registry=registry, machine_agent=machine_agent)
