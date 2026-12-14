"""Tests for ``agent/cgroup.py`` cgroup parsing and owner attribution."""

import json
from datetime import timedelta

import pytest

from agent.cgroup import (
    ContainerInfo,
    collect_process_attributions,
    parse_cgroup_content,
    parse_docker_inspect,
    parse_docker_ps_ids,
    resolve_container_owner,
    stop_non_keep_containers,
)
from agent.state import Holder, State
from agent.system import CommandResult
from tests.agent.conftest import FakeCommandRunner


class TestCgroupParsing:
    @pytest.mark.parametrize(
        ("content", "expected_kind", "expected_uid", "expected_cid"),
        [
            (
                "0::/user.slice/user-20001.slice/session-3.scope\n",
                "user",
                20001,
                None,
            ),
            (
                "12:pids:/user.slice/user-25000.slice/user@25000.service/app.slice\n",
                "user",
                25000,
                None,
            ),
            (
                "0::/system.slice/docker-0123456789abcdef0123456789abcdef.scope\n",
                "container",
                None,
                "0123456789abcdef0123456789abcdef",
            ),
            (
                "0::/docker/abcdef0123456789abcdef\n",
                "container",
                None,
                "abcdef0123456789abcdef",
            ),
        ],
    )
    def test_parses_user_slice_and_docker_scope(
        self,
        content: str,
        expected_kind: str,
        expected_uid: int | None,
        expected_cid: str | None,
    ):
        parsed = parse_cgroup_content(content)

        assert parsed is not None
        assert parsed.kind == expected_kind
        assert parsed.uid == expected_uid
        assert parsed.container_id == expected_cid

    @pytest.mark.parametrize(
        "content",
        [
            "0::/user.slice/user-1000.slice/session-1.scope\n",
            "0::/user.slice/user-60000.slice/session-1.scope\n",
            "0::/system.slice/sshd.service\n",
            "",
        ],
    )
    def test_ignores_non_managed_uids_and_system_slices(self, content: str):
        assert parse_cgroup_content(content) is None


class TestDockerInspection:
    def test_parses_docker_ps_and_inspect_labels(self):
        ps_ids = parse_docker_ps_ids("aaa111222333\n\nbbb444555666\n")
        assert ps_ids == ["aaa111222333", "bbb444555666"]

        inspect_json = json.dumps(
            [
                {
                    "Id": "aaa111222333444555",
                    "Name": "/exporter",
                    "State": {"Running": True, "Pid": 111},
                    "Config": {"Labels": {"mlgate.keep": "true"}},
                },
                {
                    "Id": "bbb444555666777888",
                    "Name": "/train-job",
                    "State": {"Running": True, "Pid": 222},
                    "Config": {"Labels": {}},
                },
            ]
        )
        containers = parse_docker_inspect(inspect_json)

        assert len(containers) == 2
        assert containers[0].name == "exporter"
        assert containers[0].keep is True
        assert containers[1].name == "train-job"
        assert containers[1].keep is False


class TestOwnerAttribution:
    def test_attributes_idle_leftovers_and_respects_admins_and_keep_label(self):
        state = State(last_holder="alice")
        assert resolve_container_owner(state) == "alice"

        proc_cgroups = {
            101: "0::/user.slice/user-20001.slice/session-1.scope\n",
            102: "0::/user.slice/user-20002.slice/session-2.scope\n",
            201: "0::/system.slice/docker-aaa111222333444555.scope\n",
            202: "0::/system.slice/docker-bbb444555666777888.scope\n",
        }
        uid_to_user = {20001: "alice", 20002: "gop"}
        admins = {"gop"}
        containers = [
            ContainerInfo("aaa111222333444555", "exporter", True, 201, keep=True),
            ContainerInfo("bbb444555666777888", "train", True, 202, keep=False),
        ]

        snap = collect_process_attributions(
            proc_cgroups, uid_to_user, admins, state, containers
        )

        # Admin gop (102) and keep=true container (201) are excluded.
        assert snap.pid_owners == {
            101: ("alice", "process"),
            202: ("alice", "container"),
        }
        assert snap.leftovers == (("alice", "container"), ("alice", "process"))
        assert snap.leftover_user_uids == (("alice", 20001),)
        assert [c.container_id for c in snap.non_keep_containers] == [
            "bbb444555666777888"
        ]

    def test_occupied_machine_has_no_leftovers_but_retains_pid_owners(self, fixed_now):
        state = State(
            holder=Holder(
                user="bob",
                since=fixed_now,
                expires=fixed_now + timedelta(hours=1),
            ),
            last_holder="alice",
        )
        proc_cgroups = {
            101: "0::/user.slice/user-20003.slice/session-1.scope\n",
            202: "0::/system.slice/docker-bbb444555666777888.scope\n",
        }
        snap = collect_process_attributions(
            proc_cgroups,
            {20003: "bob"},
            set(),
            state,
            [ContainerInfo("bbb444555666777888", "train", True, 202, keep=False)],
        )

        assert snap.leftovers == ()
        assert snap.pid_owners == {
            101: ("bob", "process"),
            202: ("bob", "container"),
        }

    def test_stop_non_keep_containers_uses_array_args(
        self, fake_runner: FakeCommandRunner
    ):
        fake_runner.when(
            ["docker", "ps"],
            CommandResult(returncode=0, stdout="keep111\nwork222\n"),
        )
        fake_runner.when(
            ["docker", "inspect"],
            CommandResult(
                returncode=0,
                stdout=json.dumps(
                    [
                        {
                            "Id": "keep111",
                            "Name": "/keep",
                            "State": {"Running": True, "Pid": 1},
                            "Config": {"Labels": {"mlgate.keep": "true"}},
                        },
                        {
                            "Id": "work222",
                            "Name": "/work",
                            "State": {"Running": True, "Pid": 2},
                            "Config": {"Labels": {}},
                        },
                    ]
                ),
            ),
        )

        stopped = stop_non_keep_containers(fake_runner, grace_s=15)

        assert stopped == ["work222"]
        assert fake_runner.calls[-1].args == ("docker", "stop", "-t", "15", "work222")
