"""Tests for ``mlgate_core.usecases.periodic``."""

from datetime import timedelta

from mlgate_core.types import (
    AgentEvent,
    BasePackages,
    CoreConfig,
    GitSyncState,
    MachineDef,
)
from mlgate_core.usecases.periodic import (
    poll_events_1m,
    run_1h_tasks,
    run_5m_tasks,
    run_7d_reminders,
)
from tests.mlgate_core.conftest import (
    FakeBackupRunner,
    FakeClock,
    FakeGitSource,
    FakeMachineAgent,
    FakeMetricsClient,
    FakeNasManager,
    FakeSelfUpdater,
    FakeTailscaleClient,
    InMemoryRegistry,
    MemoryNotifier,
    make_machine,
)


class TestPeriodicUseCases:
    async def test_poll_events_dispatches_all_async_event_kinds_once(
        self,
        registry: InMemoryRegistry,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        now = clock.now()
        m = make_machine("gpu-a")
        registry.upsert_machine(m)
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

        # Pre-record seq=1 as inline-notified so poll skips it cleanly
        registry.record_event(
            at=now,
            machine="gpu-a",
            seq=1,
            kind="booked",
            user_id=2,
            payload={},
            notified=True,
        )

        machine_agent.events_by_machine["gpu-a"] = [
            AgentEvent(
                seq=1, at=now, kind="booked", user="bob", payload={"holder": "alice"}
            ),
            AgentEvent(
                seq=2,
                at=now,
                kind="expiring",
                user="alice",
                payload={"has_queue": True},
            ),
            AgentEvent(seq=3, at=now, kind="expired", user="alice", payload={}),
            AgentEvent(
                seq=4,
                at=now,
                kind="handover",
                user="bob",
                payload={
                    "old_user": "alice",
                    "new_user": "bob",
                    "desktop_credentials": {
                        "user": "bob",
                        "rdp_port": 3389,
                        "sunshine_port": 47990,
                        "password": "pw",
                    },
                },
            ),
            AgentEvent(
                seq=5,
                at=now,
                kind="reboot",
                user=None,
                payload={"reason": "unattended_upgrade"},
            ),
            AgentEvent(
                seq=6,
                at=now,
                kind="reboot",
                user="alice",
                payload={"reason": "user_sudo"},
            ),
            AgentEvent(
                seq=7,
                at=now,
                kind="desktop_recovered",
                user="bob",
                payload={
                    "user": "bob",
                    "rdp_port": 3389,
                    "sunshine_port": 47990,
                    "password": "pw2",
                },
            ),
            AgentEvent(
                seq=8,
                at=now,
                kind="desktop_recover_failed",
                user="bob",
                payload={"user": "bob", "error": "gdm error"},
            ),
            AgentEvent(seq=9, at=now, kind="state_corrupted", user=None, payload={}),
        ]

        res = await poll_events_1m(
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            config=core_config,
        )
        assert res.events_processed == 8
        assert registry.get_machine("gpu-a").events_seq == 9  # type: ignore[union-attr]
        assert any(
            n.kind == "expiring" and "予約者" in n.message.content
            for n in notifier.sent
        )
        assert any(
            n.kind == "unattended_reboot" and n.destination == "channel:admin"
            for n in notifier.sent
        )
        assert any(
            n.kind == "user_reboot" and n.destination == "channel:activity"
            for n in notifier.sent
        )
        assert any(
            n.kind == "desktop_recovered" and n.destination == "dm:d-bob"
            for n in notifier.sent
        )
        assert any(
            n.kind == "desktop_recover_failed" and n.destination == "dm:d-bob"
            for n in notifier.sent
        )
        assert any(
            n.kind == "state_corrupted" and n.destination == "channel:alerts"
            for n in notifier.sent
        )

        # Second poll produces zero duplicates
        notifier.sent.clear()
        res2 = await poll_events_1m(
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            config=core_config,
        )
        assert res2.events_processed == 0
        assert notifier.sent == []

    async def test_5m_1h_and_7d_periodic_tasks(
        self,
        registry: InMemoryRegistry,
        machine_agent: FakeMachineAgent,
        nas: FakeNasManager,
        tailscale: FakeTailscaleClient,
        metrics: FakeMetricsClient,
        notifier: MemoryNotifier,
        backup: FakeBackupRunner,
        clock: FakeClock,
        base_packages: BasePackages,
        core_config: CoreConfig,
    ):
        now = clock.now()
        m = make_machine("gpu-a")
        m_unsynced = make_machine("gpu-b")
        registry.upsert_machine(m)
        registry.upsert_machine(m_unsynced)
        registry.set_machine_sync_flags(
            "gpu-b", config_synced=False, packages_synced=False, admins_synced=False
        )

        u = registry.create_user(
            discord_id="d-alice",
            username="alice",
            uid=20000,
            ts_email="alice@example.com",
            is_admin=True,
            created_at=now,
        )
        registry.add_ssh_key(
            user_id=u.id,
            key="ssh-ed25519 AAAAC3Alice",
            comment=None,
            fingerprint="SHA256:alice",
            added_at=now,
        )
        registry.upsert_account(
            user_id=u.id,
            machine="gpu-a",
            state="active",
            keys_synced=False,
            ts_invite_id=None,
            created_at=now,
        )

        # 5m git sync + self-update
        git_src = FakeGitSource(
            GitSyncState(
                commit_sha="sha-2",
                machines=(
                    MachineDef("gpu-a", "192.168.250.21", "debian", "nvidia", 1, True),
                    MachineDef("gpu-b", "192.168.250.22", "debian", "nvidia", 1, True),
                ),
                base_packages=base_packages,
                alerts=(),
                machines_yaml_hash="mh1",
                base_packages_hash="bh1",
                alerts_hash="ah1",
                ci_passed=True,
            )
        )
        updater = FakeSelfUpdater()
        res5 = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=updater,
            config=core_config,
        )
        assert res5.git_synced is True
        assert updater.calls == ["sha-2"]

        # 1h retry + backup
        registry.set_machine_sync_flags(
            "gpu-b", config_synced=False, packages_synced=False, admins_synced=False
        )
        res1h = await run_1h_tasks(
            base_packages=base_packages,
            registry=registry,
            machine_agent=machine_agent,
            nas=nas,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            backup=backup,
            clock=clock,
            config=core_config,
        )
        assert res1h.retried_keys == 1
        assert res1h.retried_admins >= 1
        assert res1h.retried_config == 1
        assert res1h.retried_packages == 1
        assert backup.runs == 1

        # 7d pending package reminder
        pkg = registry.create_package(
            name="ripgrep",
            target="all",
            state="pending",
            reason="fast grep",
            requested_by=u.id,
            requested_at=now,
        )
        assert (
            await run_7d_reminders(
                registry=registry,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )
        ).reminded_packages == ()

        clock.advance(timedelta(days=7))
        rem1 = await run_7d_reminders(
            registry=registry,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert rem1.reminded_packages == (pkg.name,)

        # Does not repeat before another 7d passes
        rem2 = await run_7d_reminders(
            registry=registry,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert rem2.reminded_packages == ()

    async def test_5m_self_updater_runs_after_ci_transitions_to_passed(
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
        registry.upsert_machine(make_machine("gpu-a"))
        git_src = FakeGitSource(
            GitSyncState(
                commit_sha="sha-ci",
                machines=(
                    MachineDef("gpu-a", "192.168.250.21", "debian", "nvidia", 1, True),
                ),
                base_packages=base_packages,
                alerts=(),
                machines_yaml_hash="mh1",
                base_packages_hash="bh1",
                alerts_hash="ah1",
                ci_passed=False,
            )
        )
        updater = FakeSelfUpdater()

        res1 = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=updater,
            config=core_config,
        )
        assert res1.git_synced is True
        assert res1.self_update is None
        assert updater.calls == []

        # CI passes on subsequent 5m tick for same commit -> self_updater runs once
        git_src.state = GitSyncState(
            commit_sha="sha-ci",
            machines=git_src.state.machines,
            base_packages=base_packages,
            alerts=(),
            machines_yaml_hash="mh1",
            base_packages_hash="bh1",
            alerts_hash="ah1",
            ci_passed=True,
        )
        res2 = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=updater,
            config=core_config,
        )
        assert res2.git_synced is False
        assert res2.self_update is not None
        assert updater.calls == ["sha-ci"]

        # Next 5m tick does not re-run updater for same commit
        res3 = await run_5m_tasks(
            git_source=git_src,
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            self_updater=updater,
            config=core_config,
        )
        assert res3.self_update is None
        assert updater.calls == ["sha-ci"]
