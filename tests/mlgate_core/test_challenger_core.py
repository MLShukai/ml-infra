"""Challenger Gate 2 regression probes for ``mlgate_core`` invariants."""

from datetime import timedelta

import pytest

from mlgate_core import render
from mlgate_core.errors import PermissionDeniedError, ValidationError
from mlgate_core.types import (
    Actor,
    AgentEvent,
    BasePackages,
    CoreConfig,
    DesktopCredentials,
    GitSyncState,
    KeyLineResult,
    MachineDef,
    MachineMetrics,
    MachineStatusEntry,
    PackageRecord,
    RegisterResult,
    User,
)
from mlgate_core.usecases.config_ops import set_config
from mlgate_core.usecases.keys import add_keys, list_keys, remove_key
from mlgate_core.usecases.machines import sync_machines_from_yaml
from mlgate_core.usecases.occupancy import (
    desktop_control,
    release_machines,
    request_machines,
    wipe_machines,
)
from mlgate_core.usecases.periodic import poll_events_1m
from mlgate_core.usecases.status import get_status_detail, get_status_list
from mlgate_core.usecases.users import register
from tests.mlgate_core.conftest import (
    FakeClock,
    FakeKeyInspector,
    FakeMachineAgent,
    FakeMetricsClient,
    FakeNasManager,
    FakeTailscaleClient,
    InMemoryRegistry,
    MemoryNotifier,
    make_machine,
)


class TestEventDedupAndAsyncRouting:
    async def test_inline_emitted_seqs_never_double_notify_even_with_seq_gap(
        self,
        registry: InMemoryRegistry,
        key_inspector: FakeKeyInspector,
        nas: FakeNasManager,
        tailscale: FakeTailscaleClient,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        now = clock.now()
        m = make_machine("gpu-a", tags=("nvidia", "debian", "remote-desktop"))
        registry.upsert_machine(m)
        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        bob = Actor("d-bob", has_user_role=True, has_admin_role=False)
        carol = Actor("d-carol", has_user_role=True, has_admin_role=False)

        for actor, uname in ((alice, "alice"), (bob, "bob"), (carol, "carol")):
            await register(
                actor,
                uname,
                f"ssh-ed25519 AAAAC3Nza{uname}Key {uname}",
                f"{uname}@example.com",
                registry=registry,
                key_inspector=key_inspector,
                nas=nas,
                tailscale=tailscale,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Simulate leftover killed inline + booked inline + out-of-band tick seq gap
        machine_agent.leftovers["gpu-a"] = ["carol"]
        notifier.sent.clear()
        acq = await request_machines(
            alice,
            "gpu-a",
            "2d",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert acq.outcomes[0].status == "acquired"
        assert any(
            n.kind == "leftover_killed" and n.destination == "dm:d-carol"
            for n in notifier.sent
        )

        # Inject an unpolled tick event (seq=2) before inline booked (seq=3)
        machine_agent.events_by_machine["gpu-a"].append(
            AgentEvent(
                seq=2,
                at=now + timedelta(minutes=1),
                kind="expiring",
                user="alice",
                payload={"has_queue": False},
            )
        )
        machine_agent.next_seq["gpu-a"] = 3

        notifier.sent.clear()
        q_res = await request_machines(
            bob,
            "gpu-a",
            "1d",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert q_res.outcomes[0].status == "queued"
        assert any(
            n.kind == "booked" and n.destination == "dm:d-alice" for n in notifier.sent
        )
        assert any(
            n.kind == "booked" and n.destination == "channel:activity"
            for n in notifier.sent
        )

        # Poll should dispatch ONLY seq=2 (expiring), skipping seq=1 and seq=3!
        notifier.sent.clear()
        poll_res = await poll_events_1m(
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            config=core_config,
        )
        assert poll_res.events_processed == 1
        assert [(n.destination, n.kind) for n in notifier.sent] == [
            ("dm:d-alice", "expiring")
        ]
        assert registry.get_machine("gpu-a").events_seq == 3  # type: ignore[union-attr]

        # Inline handover on release + inline released on wipe do not re-notify on poll
        notifier.sent.clear()
        rel = await release_machines(
            alice,
            "gpu-a",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert rel.outcomes[0].status == "handover"
        assert len([n for n in notifier.sent if n.kind == "handover"]) == 3

        notifier.sent.clear()
        wipe = await wipe_machines(
            bob,
            "gpu-a",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert wipe.outcomes[0].account_purged is True
        assert any(
            n.kind == "released" and n.destination == "channel:activity"
            for n in notifier.sent
        )

        notifier.sent.clear()
        poll_after = await poll_events_1m(
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            config=core_config,
        )
        assert poll_after.events_processed == 0
        assert notifier.sent == []

    async def test_out_of_band_events_route_to_exact_channels_once(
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
        machine_agent.events_by_machine["gpu-a"] = [
            AgentEvent(
                seq=1,
                at=now,
                kind="expiring",
                user="alice",
                payload={"has_queue": False},
            ),
            AgentEvent(seq=2, at=now, kind="expired", user="alice", payload={}),
            AgentEvent(
                seq=3,
                at=now,
                kind="desktop_recovered",
                user="alice",
                payload={
                    "user": "alice",
                    "rdp_port": 3389,
                    "sunshine_port": 47990,
                    "password": "pw",
                },
            ),
            AgentEvent(
                seq=4,
                at=now,
                kind="desktop_recover_failed",
                user="alice",
                payload={"user": "alice", "error": "gdm down"},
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
            AgentEvent(seq=7, at=now, kind="state_corrupted", user=None, payload={}),
        ]

        res = await poll_events_1m(
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            config=core_config,
        )
        assert res.events_processed == 7
        routed = [(n.destination, n.kind) for n in notifier.sent]
        assert routed == [
            ("dm:d-alice", "expiring"),
            ("dm:d-alice", "expired"),
            ("channel:activity", "expired"),
            ("dm:d-alice", "desktop_recovered"),
            ("dm:d-alice", "desktop_recover_failed"),
            ("channel:admin", "unattended_reboot"),
            ("channel:activity", "user_reboot"),
            ("channel:alerts", "state_corrupted"),
            ("channel:admin", "state_corrupted"),
        ]

        notifier.sent.clear()
        res_repeat = await poll_events_1m(
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            config=core_config,
        )
        assert res_repeat.events_processed == 0
        assert notifier.sent == []


class TestRoleStripAndLifecycleBoundaries:
    async def test_stripped_role_blocks_all_user_commands_while_preserving_occupancy(
        self,
        registry: InMemoryRegistry,
        key_inspector: FakeKeyInspector,
        nas: FakeNasManager,
        tailscale: FakeTailscaleClient,
        machine_agent: FakeMachineAgent,
        metrics: FakeMetricsClient,
        notifier: MemoryNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        registry.upsert_machine(
            make_machine("gpu-a", tags=("nvidia", "debian", "remote-desktop"))
        )
        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)
        await register(
            alice,
            "alice",
            "ssh-ed25519 AAAAC3NzaAliceKey1 alice",
            "alice@example.com",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        await request_machines(
            alice,
            "gpu-a",
            "1d",
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert machine_agent.holders["gpu-a"][0] == "alice"

        stripped = Actor("d-alice", has_user_role=False, has_admin_role=False)
        for coro in (
            request_machines(
                stripped,
                "gpu-a",
                "1d",
                registry=registry,
                machine_agent=machine_agent,
                tailscale=tailscale,
                notifier=notifier,
                clock=clock,
            ),
            release_machines(
                stripped,
                "gpu-a",
                registry=registry,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
            ),
            wipe_machines(
                stripped,
                "gpu-a",
                registry=registry,
                machine_agent=machine_agent,
                tailscale=tailscale,
                notifier=notifier,
                clock=clock,
            ),
            desktop_control(
                stripped,
                "gpu-a",
                "on",
                registry=registry,
                machine_agent=machine_agent,
                notifier=notifier,
            ),
            add_keys(
                stripped,
                "ssh-ed25519 BBBBB3NewKey",
                registry=registry,
                key_inspector=key_inspector,
                machine_agent=machine_agent,
                clock=clock,
            ),
            remove_key(
                stripped,
                "alice",
                registry=registry,
                machine_agent=machine_agent,
                clock=clock,
            ),
            list_keys(stripped, registry=registry, machine_agent=machine_agent),
            get_status_list(
                stripped,
                "all",
                registry=registry,
                machine_agent=machine_agent,
                metrics=metrics,
                clock=clock,
            ),
            get_status_detail(
                stripped,
                "gpu-a",
                registry=registry,
                machine_agent=machine_agent,
                metrics=metrics,
                clock=clock,
            ),
        ):
            with pytest.raises(PermissionDeniedError):
                await coro

        assert machine_agent.holders["gpu-a"][0] == "alice"

    async def test_reregister_rejects_username_change_clears_invites_and_last_key_protected(
        self,
        registry: InMemoryRegistry,
        key_inspector: FakeKeyInspector,
        nas: FakeNasManager,
        tailscale: FakeTailscaleClient,
        machine_agent: FakeMachineAgent,
        notifier: MemoryNotifier,
        clock: FakeClock,
        core_config: CoreConfig,
    ):
        registry.upsert_machine(make_machine("gpu-a", ts_device_id="dev-a"))
        registry.upsert_machine(
            make_machine("gpu-b", ts_device_id="dev-b", sort_order=1)
        )
        alice = Actor("d-alice", has_user_role=True, has_admin_role=False)

        reg = await register(
            alice,
            "alice",
            "ssh-ed25519 AAAAC3NzaAliceKey1 key-1",
            "alice@old.example.com",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )

        # Cannot remove the sole key
        with pytest.raises(ValidationError):
            await remove_key(
                alice,
                "key-1",
                registry=registry,
                machine_agent=machine_agent,
                clock=clock,
            )

        # Add second key, delete first, then second cannot be removed
        await add_keys(
            alice,
            "ssh-ed25519 BBBBB3NzaAliceKey2 key-2",
            registry=registry,
            key_inspector=key_inspector,
            machine_agent=machine_agent,
            clock=clock,
        )
        await remove_key(
            alice,
            "key-1",
            registry=registry,
            machine_agent=machine_agent,
            clock=clock,
        )
        with pytest.raises(ValidationError):
            await remove_key(
                alice,
                "key-2",
                registry=registry,
                machine_agent=machine_agent,
                clock=clock,
            )
        assert len(registry.list_ssh_keys(reg.user.id)) == 1

        # Create invites on two machines
        inv_a = await tailscale.create_device_invite("dev-a", "alice@old.example.com")
        inv_b = await tailscale.create_device_invite("dev-b", "alice@old.example.com")
        registry.upsert_account(
            user_id=reg.user.id,
            machine="gpu-a",
            state="active",
            keys_synced=True,
            ts_invite_id=inv_a.id,
            created_at=clock.now(),
        )
        registry.upsert_account(
            user_id=reg.user.id,
            machine="gpu-b",
            state="active",
            keys_synced=True,
            ts_invite_id=inv_b.id,
            created_at=clock.now(),
        )

        # Reject username change
        with pytest.raises(ValidationError):
            await register(
                alice,
                "alice_renamed",
                "",
                "alice@new.example.com",
                registry=registry,
                key_inspector=key_inspector,
                nas=nas,
                tailscale=tailscale,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
                config=core_config,
            )

        # Same username with changed ts_email clears both invites
        res2 = await register(
            alice,
            "alice",
            "",
            "alice@new.example.com",
            registry=registry,
            key_inspector=key_inspector,
            nas=nas,
            tailscale=tailscale,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=core_config,
        )
        assert res2.is_update is True
        assert res2.ts_email_changed is True
        assert res2.invites_cleared == 2
        assert inv_a.id in tailscale.deleted_invites
        assert inv_b.id in tailscale.deleted_invites
        assert registry.get_account(reg.user.id, "gpu-a").ts_invite_id is None  # type: ignore[union-attr]
        assert registry.get_account(reg.user.id, "gpu-b").ts_invite_id is None  # type: ignore[union-attr]


class TestConfigConflictAndEnvTagRendering:
    async def test_config_set_rejects_conflict_and_git_sync_warns_and_falls_back(
        self,
        registry: InMemoryRegistry,
        machine_agent: FakeMachineAgent,
        metrics: FakeMetricsClient,
        tailscale: FakeTailscaleClient,
        notifier: MemoryNotifier,
        clock: FakeClock,
        base_packages: BasePackages,
    ):
        cfg_dev = CoreConfig(env_tag="[dev]")
        registry.upsert_machine(
            make_machine("gpu-a", tags=("nvidia", "debian"), gpus=1)
        )
        registry.upsert_machine(
            make_machine("gpu-b", tags=("amd", "multigpu", "debian"), gpu="amd", gpus=2)
        )
        admin = Actor(
            "d-admin", has_user_role=True, has_admin_role=True, username="gopadmin"
        )

        await set_config(
            admin,
            "notify.expiring_before",
            "45m",
            "*",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=cfg_dev,
        )
        await set_config(
            admin,
            "notify.expiring_before",
            "30m",
            "tag:nvidia",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=cfg_dev,
        )
        await set_config(
            admin,
            "notify.expiring_before",
            "15m",
            "tag:multigpu",
            registry=registry,
            machine_agent=machine_agent,
            notifier=notifier,
            clock=clock,
            config=cfg_dev,
        )

        # Direct /config set conflict is rejected cleanly
        with pytest.raises(ValidationError) as exc:
            await set_config(
                admin,
                "notify.expiring_before",
                "10m",
                "tag:debian",
                registry=registry,
                machine_agent=machine_agent,
                notifier=notifier,
                clock=clock,
                config=cfg_dev,
            )
        assert "gpu-a" in str(exc.value)
        assert not registry.list_settings(
            key="notify.expiring_before", scope="tag:debian"
        )

        # Git sync introduces 'multigpu' onto gpu-a -> warns #ml-admin and falls back to '*' (45m=2700s)
        notifier.sent.clear()
        sync_res = await sync_machines_from_yaml(
            GitSyncState(
                commit_sha="sha-conflict",
                machines=(
                    MachineDef("gpu-a", "192.168.250.21", "debian", "nvidia", 2, True),
                    MachineDef("gpu-b", "192.168.250.22", "debian", "amd", 2, True),
                ),
                base_packages=base_packages,
                alerts=(),
                machines_yaml_hash="mh",
                base_packages_hash="bh",
                alerts_hash="ah",
                ci_passed=True,
            ),
            registry=registry,
            machine_agent=machine_agent,
            tailscale=tailscale,
            metrics=metrics,
            notifier=notifier,
            clock=clock,
            config=cfg_dev,
        )
        assert sync_res.tag_conflicts == (
            "gpu-a / notify.expiring_before: multigpu, nvidia",
        )
        assert (
            machine_agent.machine_configs["gpu-a"]["notify_expiring_before_s"] == 2700
        )
        admin_msgs = [
            n.message.content for n in notifier.sent if n.destination == "channel:admin"
        ]
        assert any(
            "タグ設定競合" in msg and msg.endswith("[dev]") for msg in admin_msgs
        )

    def test_render_env_tag_non_prod_vs_prod(self, clock: FakeClock):
        now = clock.now()
        user = User(1, "d1", "alice", 20000, "alice@example.com", False, now)
        m = make_machine("gpu-a")
        entry = MachineStatusEntry(
            machine=m,
            metrics=MachineMetrics(
                machine="gpu-a",
                up=True,
                tick_timestamp=now,
                down_since_seconds=None,
                cpu_cores=8,
                load1=0.1,
                mem_used_bytes=1024**3,
                mem_total_bytes=8 * 1024**3,
                disk_root_ratio=0.1,
                disk_home_ratio=0.1,
                nas_mounted=True,
                maintenance=False,
                holder=None,
                holder_expires=None,
                queue=(),
                last_holder=None,
                leftovers=(),
                logged_in_users=(),
                gpus=(),
            ),
            visual_status="idle",
        )
        pkg = PackageRecord(
            1, "ripgrep", "all", "pending", "search", 1, now, None, None, None
        )
        creds = DesktopCredentials("alice", 3389, 47990, "pw")

        samples = [
            lambda tag: render.render_status_board_page([entry], now, env_tag=tag),
            lambda tag: render.render_register_reply(
                RegisterResult(
                    False, user, (KeyLineResult(1, True, "SHA256:a", "pc"),), True
                ),
                env_tag=tag,
            ),
            lambda tag: render.render_desktop_credentials_dm(
                "gpu-a", creds, tailnet="t.ts.net", env_tag=tag
            ),
            lambda tag: render.render_package_approval_request(
                pkg, "alice", "14.1", "grep", ("gpu-a",), env_tag=tag
            ),
            lambda tag: render.render_error("err", env_tag=tag),
        ]

        for fn in samples:
            for non_prod_tag in ("[dev]", "[test]"):
                msg = fn(non_prod_tag)
                assert non_prod_tag in msg.content or any(
                    non_prod_tag in (e.footer or "") for e in msg.embeds
                )
            prod_msg = fn("")
            assert "[dev]" not in prod_msg.content and "[test]" not in prod_msg.content
            for emb in prod_msg.embeds:
                assert "[dev]" not in (emb.footer or "")
                assert "[test]" not in (emb.footer or "")
