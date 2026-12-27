"""SSH public key management use cases (``/key add|remove|list``)."""

from mlgate_core.errors import NotFoundError, ValidationError
from mlgate_core.ports import (
    Clock,
    Hypervisor,
    KeyInspector,
    Notifier,
    Registry,
    TailscaleClient,
)
from mlgate_core.types import (
    Actor,
    AddKeysResult,
    CoreConfig,
    KeyLineResult,
    ListKeysResult,
    RemoveKeyResult,
    SshKey,
    VmState,
)
from mlgate_core.usecases._common import require_actor_user
from mlgate_core.validation import parse_ssh_keys, resolve_setting


def _max_keys_per_user(registry: Registry) -> int:
    val, _ = resolve_setting(
        "keys.max_per_user", registry.list_settings(key="keys.max_per_user")
    )
    return int(val)


async def _push_keys_to_user_vms(
    user_id: int,
    username: str,
    registry: Registry,
    hypervisor: Hypervisor,
) -> list[tuple[str, bool, str | None]]:
    keys = [k.key for k in registry.list_ssh_keys(user_id)]
    results: list[tuple[str, bool, str | None]] = []
    target_states: frozenset[VmState] = frozenset(
        {"running", "stopped", "start_queued"}
    )
    for vm in registry.list_vms(user_id=user_id, states=target_states):
        if vm.node is None or vm.vmid is None:
            continue
        node = registry.get_node(vm.node)
        if node is None:
            continue
        try:
            await hypervisor.sync_ssh_keys(
                node,
                vmid=vm.vmid,
                username=username,
                ssh_keys=keys,
                is_running=(vm.state == "running"),
            )
            results.append((vm.name, True, None))
        except Exception as exc:
            results.append((vm.name, False, str(exc)))
    return results


def _find_matching_key(keys: list[SshKey], selector: str) -> SshKey:
    cleaned = selector.strip()
    if not cleaned:
        raise ValidationError("削除する鍵を指定してください")

    if cleaned.isdigit():
        key_id = int(cleaned)
        for k in keys:
            if k.id == key_id:
                return k

    exact_fp = [k for k in keys if k.fingerprint == cleaned]
    if len(exact_fp) == 1:
        return exact_fp[0]

    suffix_matches = [
        k
        for k in keys
        if k.fingerprint.endswith(cleaned)
        or (k.comment is not None and k.comment == cleaned)
    ]
    if len(suffix_matches) == 1:
        return suffix_matches[0]
    if len(suffix_matches) > 1:
        raise ValidationError(
            f"複数の鍵が '{cleaned}' に一致します。指紋で一意に指定してください"
        )
    raise NotFoundError(f"指定された鍵 '{cleaned}' が見つかりません")


async def add_keys(
    actor: Actor,
    raw_keys: str,
    *,
    registry: Registry,
    key_inspector: KeyInspector,
    hypervisor: Hypervisor,
    clock: Clock,
    tailscale: TailscaleClient | None = None,
    notifier: Notifier | None = None,
    config: CoreConfig | None = None,
) -> AddKeysResult:
    """Validate and add SSH public keys, then push to all running/stopped VMs."""
    user = await require_actor_user(
        actor,
        registry,
        tailscale=tailscale,
        notifier=notifier,
        command="/key add",
        config=config,
    )
    parsed_lines = parse_ssh_keys(raw_keys, key_inspector)
    if not parsed_lines:
        raise ValidationError("追加する SSH 公開鍵を 1 本以上入力してください")

    existing = registry.list_ssh_keys(user.id)
    existing_fps = {k.fingerprint for k in existing}
    max_keys = _max_keys_per_user(registry)
    now = clock.now()

    line_results: list[KeyLineResult] = []
    added_count = 0

    for parsed in parsed_lines:
        if not parsed.ok or not parsed.normalized_key or not parsed.fingerprint:
            line_results.append(
                KeyLineResult(
                    line_number=parsed.line_number,
                    ok=False,
                    error=parsed.error,
                )
            )
            continue
        if parsed.fingerprint in existing_fps:
            line_results.append(
                KeyLineResult(
                    line_number=parsed.line_number,
                    ok=False,
                    fingerprint=parsed.fingerprint,
                    error="この公開鍵はすでに登録されています",
                )
            )
            continue
        if len(existing) + added_count >= max_keys:
            line_results.append(
                KeyLineResult(
                    line_number=parsed.line_number,
                    ok=False,
                    fingerprint=parsed.fingerprint,
                    error=f"鍵の上限（{max_keys} 本）に達しています",
                )
            )
            continue

        registry.add_ssh_key(
            user_id=user.id,
            key=parsed.normalized_key,
            comment=parsed.comment,
            fingerprint=parsed.fingerprint,
            added_at=now,
        )
        existing_fps.add(parsed.fingerprint)
        added_count += 1
        line_results.append(
            KeyLineResult(
                line_number=parsed.line_number,
                ok=True,
                fingerprint=parsed.fingerprint,
                comment=parsed.comment,
            )
        )

    vm_results: list[tuple[str, bool, str | None]] = []
    if added_count > 0:
        vm_results = await _push_keys_to_user_vms(
            user.id, user.username, registry, hypervisor
        )

    return AddKeysResult(
        user=user,
        key_results=tuple(line_results),
        added_count=added_count,
        vm_results=tuple(vm_results),
    )


async def remove_key(
    actor: Actor,
    key_selector: str,
    *,
    registry: Registry,
    hypervisor: Hypervisor,
    clock: Clock,
    tailscale: TailscaleClient | None = None,
    notifier: Notifier | None = None,
    config: CoreConfig | None = None,
) -> RemoveKeyResult:
    """Remove an SSH public key (forbidding removal of the last key)."""
    _ = clock
    user = await require_actor_user(
        actor,
        registry,
        tailscale=tailscale,
        notifier=notifier,
        command="/key remove",
        config=config,
    )
    keys = registry.list_ssh_keys(user.id)
    target = _find_matching_key(keys, key_selector)
    if len(keys) <= 1:
        raise ValidationError(
            "最後の 1 本は削除できません。先に新しい鍵を追加してください"
        )

    registry.delete_ssh_key(target.id)
    vm_results = await _push_keys_to_user_vms(
        user.id, user.username, registry, hypervisor
    )

    return RemoveKeyResult(
        user=user,
        removed_key=target,
        vm_results=tuple(vm_results),
    )


async def list_keys(
    actor: Actor,
    *,
    registry: Registry,
    tailscale: TailscaleClient | None = None,
    notifier: Notifier | None = None,
    config: CoreConfig | None = None,
) -> ListKeysResult:
    """Return all SSH public keys registered for the caller."""
    user = await require_actor_user(
        actor,
        registry,
        tailscale=tailscale,
        notifier=notifier,
        command="/key list",
        config=config,
    )
    return ListKeysResult(user=user, keys=tuple(registry.list_ssh_keys(user.id)))
