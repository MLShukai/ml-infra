"""Tests for ``mlgate_core.usecases.machines``."""

from typing import cast

from mlgate_core.types import (
    AlertRuleFile,
    BasePackages,
    CoreConfig,
    GitSyncState,
    MachineDef,
)
from mlgate_core.usecases.machines import (
    onboard_machine,
    reconcile_accounts,
    retire_machine,
    sync_admin_roles,
    sync_machines_from_yaml,
)
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeMachineAgent,
    FakeMetricsClient,
    FakeProvisionRunner,
    FakeTailscaleClient,
    InMemoryRegistry,
    MemoryNotifier,
    make_machine,
)


class TestMachinesUseCases:
    async def test_onboard_11_steps_and_publish(
        self,
        registry: InMemoryRegistry,
        machine_agent: FakeMachineAgent,
        provision: FakeProvisionRunner,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: MemoryNotifier,
        clock: FakeClock,
        base_packages: BasePackages,
        core_config: CoreConfig,
    ):
        mdef = MachineDef(
            name="gpu-new",
            ip="192.168.250.30",
            os="debian",
            gpu="nvidia",
            gpus=4,  # differs from FakeProvisionRunner inventory gpus=2 -> warning
            shared=True,
            manual_tags=("remote-desktop",),
        )
        # Seed approved extra packages matching all, tag:remote-desktop, and gpu-new
        for pkg_name, target in (
            ("ripgrep", "all"),
            ("obs-extra", "tag:remote-desktop"),
            ("gpu-new-tool", "gpu-new"),
            ("other-only", "other-box"),
        ):
            registry.create_package(
                name=pkg_name,
                target=target,
                state="approved",
                reason=None,
                requested_by=None,
                requested_at=clock.now(),
            )

        # First pass without ts_device_id stops at step 8 awaiting login URL
        res_wait = await onboard_machine(
            mdef,
            base_packages,
            registry=registry,
            machine_agent=machine_agent,
            provision=provision,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_wait.machine.state == "onboarding"
        assert res_wait.ts_login_url is not None
        assert len(res_wait.inventory_warnings) == 1

        # Re-run once ts_device_id is available -> completes steps 9-11 and publishes
        res_done = await onboard_machine(
            mdef,
            base_packages,
            ts_device_id="ts-dev-30",
            registry=registry,
            machine_agent=machine_agent,
            provision=provision,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res_done.machine.state == "active"
        assert "11_remote_desktop" in res_done.completed_steps
        assert "ts-dev-30" in tailscale.key_expiry_disabled
        assert "gpu-new" in metrics.synced_targets[-1]
        assert any(n.destination == "channel:activity" for n in notifier.sent)
        pkg_calls = [
            c for c in machine_agent.calls if c[0] == "pkg_apply" and c[1] == "gpu-new"
        ]
        assert pkg_calls
        _, applied_extras = cast(tuple[list[str], list[str]], pkg_calls[-1][2])
        assert set(applied_extras) == {"ripgrep", "obs-extra", "gpu-new-tool"}

    async def test_yaml_sync_tag_conflict_warning_and_retire_workflow(
        self,
        registry: InMemoryRegistry,
        machine_agent: FakeMachineAgent,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: MemoryNotifier,
        clock: FakeClock,
        base_packages: BasePackages,
        core_config: CoreConfig,
    ):
        now = clock.now()
        registry.upsert_machine(make_machine("gpu-a", tags=("nvidia", "debian")))
        registry.upsert_machine(
            make_machine("gpu-old", tags=("nvidia", "debian"), ts_device_id="dev-old")
        )
        registry.set_setting(
            key="kill.term_grace",
            scope="tag:nvidia",
            value="20s",
            updated_by=None,
            updated_at=now,
        )
        registry.set_setting(
            key="kill.term_grace",
            scope="tag:multigpu",
            value="30s",
            updated_by=None,
            updated_at=now,
        )

        # User active on gpu-old -> retiring waits until released
        user = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now,
        )
        registry.upsert_account(
            user_id=user.id,
            machine="gpu-old",
            state="active",
            keys_synced=True,
            ts_invite_id="inv-1",
            created_at=now,
        )
        await machine_agent.request(make_machine("gpu-old"), "alice", 3600)

        git_state = GitSyncState(
            commit_sha="abc123",
            machines=(
                MachineDef(
                    name="gpu-a",
                    ip="192.168.250.21",
                    os="debian",
                    gpu="nvidia",
                    gpus=2,  # triggers multigpu auto-tag -> conflicts with tag:nvidia!
                    shared=True,
                ),
                MachineDef(
                    name="gpu-old",
                    ip="192.168.250.22",
                    os="debian",
                    gpu="nvidia",
                    gpus=1,
                    shared=True,
                    state="retire",
                ),
            ),
            base_packages=base_packages,
            alerts=(AlertRuleFile("mlgate.rules.yml", "groups: []"),),
            machines_yaml_hash="h1",
            base_packages_hash="b1",
            alerts_hash="a1",
        )

        sync_res = await sync_machines_from_yaml(
            git_state,
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert "gpu-a" in sync_res.updated
        assert "gpu-old" in sync_res.retiring
        assert len(sync_res.tag_conflicts) == 1
        assert sync_res.base_packages_synced is True
        assert sync_res.alerts_synced is True
        # Holder notified on retire
        assert any(
            n.destination == "dm:d-alice" and n.kind == "machine_retiring"
            for n in notifier.sent
        )
        assert registry.get_machine("gpu-old").state == "retiring"  # type: ignore[union-attr]

        # Release gpu-old -> retire_machine finishes wipe & device deletion
        await machine_agent.release(make_machine("gpu-old"), "alice", admin=True)
        ret_res = await retire_machine(
            "gpu-old",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert ret_res.completed is True
        assert ret_res.wiped_users == ("alice",)
        assert "dev-old" in tailscale.deleted_devices
        assert registry.get_machine("gpu-old").state == "retired"  # type: ignore[union-attr]

    async def test_sync_admin_roles_and_reconcile_accounts(
        self,
        registry: InMemoryRegistry,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        now = clock.now()
        registry.upsert_machine(make_machine("gpu-a"))
        registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=False,
            created_at=now,
        )
        admin_res = await sync_admin_roles(
            {"d-alice"},
            registry=registry,
            machine_agent=machine_agent,
        )
        assert admin_res.updated_users == ("alice",)
        assert machine_agent.machine_admins["gpu-a"] == ["alice"]

        machine_agent.machine_accounts["gpu-a"] = {"alice": 20000, "ghost": 20050}
        rec = await reconcile_accounts(
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            config=core_config,
        )
        assert rec.max_uid_found == 20050
        assert rec.unmanaged_accounts == (("gpu-a", "ghost", 20050),)
        assert registry.allocate_next_uid() == 20051
