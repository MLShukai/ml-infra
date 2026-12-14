"""Pure cgroup / Docker owner attribution and process management helpers."""

import json
import re
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from agent.state import UID_MAX, UID_MIN, State
from agent.system import CommandRunner

_USER_SLICE_RE = re.compile(r"user-(\d+)\.slice")
_DOCKER_SCOPE_RE = re.compile(r"(?:docker-|/docker/)([0-9a-fA-F]{12,64})(?:\.scope)?")

type OwnerKind = Literal["process", "container"]


@dataclass(frozen=True, slots=True)
class CgroupOwner:
    """Parsed owner classification from a single ``/proc/<pid>/cgroup`` file."""

    kind: Literal["user", "container"]
    uid: int | None = None
    container_id: str | None = None


@dataclass(frozen=True, slots=True)
class ContainerInfo:
    """Metadata extracted from ``docker inspect``."""

    container_id: str
    name: str
    running: bool
    pid: int | None
    keep: bool


@dataclass(frozen=True, slots=True)
class ProcessSnapshot:
    """Attributed user processes, containers, and idle leftovers."""

    pid_owners: dict[int, tuple[str, OwnerKind]]
    leftovers: tuple[tuple[str, OwnerKind], ...]
    leftover_user_uids: tuple[tuple[str, int], ...]
    non_keep_containers: tuple[ContainerInfo, ...]


def parse_cgroup_content(content: str) -> CgroupOwner | None:
    """Parse ``/proc/<pid>/cgroup`` text into a managed user slice or Docker container."""
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        docker_match = _DOCKER_SCOPE_RE.search(line)
        if docker_match:
            return CgroupOwner(
                kind="container", container_id=docker_match.group(1).lower()
            )
        user_match = _USER_SLICE_RE.search(line)
        if user_match:
            uid = int(user_match.group(1))
            if UID_MIN <= uid <= UID_MAX:
                return CgroupOwner(kind="user", uid=uid)
    return None


def parse_docker_ps_ids(stdout: str) -> list[str]:
    """Parse newline-separated container IDs returned by ``docker ps -q``."""
    return [stripped for line in stdout.splitlines() if (stripped := line.strip())]


def parse_docker_inspect(json_text: str) -> list[ContainerInfo]:
    """Parse ``docker inspect`` JSON array output into ``ContainerInfo`` entries."""
    stripped = json_text.strip()
    if not stripped:
        return []
    try:
        loaded = json.loads(stripped)
    except json.JSONDecodeError:
        return []
    if not isinstance(loaded, list):
        return []

    containers: list[ContainerInfo] = []
    for item in cast(list[object], loaded):
        if not isinstance(item, dict):
            continue
        entry = cast(dict[str, object], item)
        cid_raw = entry.get("Id")
        if not isinstance(cid_raw, str) or not cid_raw:
            continue
        name_raw = entry.get("Name", "")
        name = name_raw.lstrip("/") if isinstance(name_raw, str) else ""

        state_raw = entry.get("State")
        running = False
        pid: int | None = None
        if isinstance(state_raw, dict):
            state_dict = cast(dict[str, object], state_raw)
            running_val = state_dict.get("Running")
            running = bool(running_val) if isinstance(running_val, bool) else False
            pid_val = state_dict.get("Pid")
            if (
                isinstance(pid_val, int)
                and not isinstance(pid_val, bool)
                and pid_val > 0
            ):
                pid = pid_val

        keep = False
        config_raw = entry.get("Config")
        if isinstance(config_raw, dict):
            config_dict = cast(dict[str, object], config_raw)
            labels_raw = config_dict.get("Labels")
            if isinstance(labels_raw, dict):
                labels = cast(dict[str, object], labels_raw)
                keep_val = labels.get("mlgate.keep")
                if isinstance(keep_val, bool):
                    keep = keep_val
                elif isinstance(keep_val, str):
                    keep = keep_val.strip().lower() == "true"

        containers.append(
            ContainerInfo(
                container_id=cid_raw.lower(),
                name=name,
                running=running,
                pid=pid,
                keep=keep,
            )
        )
    return containers


def resolve_container_owner(state: State) -> str | None:
    """Resolve the owner username attributed to non-keep Docker containers."""
    if state.holder is not None:
        return state.holder.user
    return state.last_holder


def _match_container(
    cid: str, containers_by_id: Mapping[str, ContainerInfo]
) -> ContainerInfo | None:
    if cid in containers_by_id:
        return containers_by_id[cid]
    for full_id, info in containers_by_id.items():
        if full_id.startswith(cid) or cid.startswith(full_id):
            return info
    return None


def collect_process_attributions(
    proc_cgroups: Mapping[int, str],
    uid_to_user: Mapping[int, str],
    admins: Set[str],
    state: State,
    containers: Sequence[ContainerInfo],
) -> ProcessSnapshot:
    """Attribute running PIDs and containers to managed non-admin users."""
    containers_by_id = {c.container_id: c for c in containers}
    non_keep = tuple(c for c in containers if c.running and not c.keep)
    container_owner = resolve_container_owner(state)
    attributed_container_owner = (
        container_owner
        if container_owner is not None and container_owner not in admins
        else None
    )

    pid_owners: dict[int, tuple[str, OwnerKind]] = {}
    idle_leftovers: set[tuple[str, OwnerKind]] = set()
    leftover_uids: set[tuple[str, int]] = set()

    for pid, cgroup_text in proc_cgroups.items():
        parsed = parse_cgroup_content(cgroup_text)
        if parsed is None:
            continue
        if parsed.kind == "user" and parsed.uid is not None:
            username = uid_to_user.get(parsed.uid)
            if username is None or username in admins:
                continue
            pid_owners[pid] = (username, "process")
            if state.holder is None:
                idle_leftovers.add((username, "process"))
                leftover_uids.add((username, parsed.uid))
        elif parsed.kind == "container" and parsed.container_id is not None:
            matched = _match_container(parsed.container_id, containers_by_id)
            if matched is not None and matched.keep:
                continue
            if attributed_container_owner is None:
                continue
            pid_owners[pid] = (attributed_container_owner, "container")
            if state.holder is None:
                idle_leftovers.add((attributed_container_owner, "container"))

    if state.holder is None and non_keep and attributed_container_owner is not None:
        idle_leftovers.add((attributed_container_owner, "container"))

    return ProcessSnapshot(
        pid_owners=pid_owners,
        leftovers=tuple(sorted(idle_leftovers)),
        leftover_user_uids=tuple(sorted(leftover_uids)),
        non_keep_containers=non_keep,
    )


def scan_proc_cgroups(proc_root: Path = Path("/proc")) -> dict[int, str]:
    """Read ``/proc/<pid>/cgroup`` contents for all readable running PIDs."""
    result: dict[int, str] = {}
    if not proc_root.is_dir():
        return result
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        cgroup_file = entry / "cgroup"
        try:
            result[pid] = cgroup_file.read_text(encoding="utf-8")
        except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
            continue
    return result


def inspect_docker_containers(runner: CommandRunner) -> list[ContainerInfo]:
    """List and inspect currently running Docker containers via ``CommandRunner``."""
    ps_res = runner.run(["docker", "ps", "-q"])
    if ps_res.returncode != 0:
        return []
    ids = parse_docker_ps_ids(ps_res.stdout)
    if not ids:
        return []
    inspect_res = runner.run(["docker", "inspect", *ids])
    if inspect_res.returncode != 0:
        return []
    return parse_docker_inspect(inspect_res.stdout)


def stop_user_slice(runner: CommandRunner, uid: int) -> None:
    """Stop ``user-<uid>.slice`` cleanly (no-op if inactive)."""
    runner.run(["systemctl", "stop", f"user-{uid}.slice"])


def stop_non_keep_containers(
    runner: CommandRunner,
    grace_s: int,
    containers: Sequence[ContainerInfo] | None = None,
) -> list[str]:
    """Stop all running Docker containers lacking ``mlgate.keep=true``."""
    inspected = (
        list(containers)
        if containers is not None
        else inspect_docker_containers(runner)
    )
    target_ids = [c.container_id for c in inspected if c.running and not c.keep]
    if not target_ids:
        return []
    runner.run(["docker", "stop", "-t", str(max(1, grace_s)), *target_ids])
    return target_ids
