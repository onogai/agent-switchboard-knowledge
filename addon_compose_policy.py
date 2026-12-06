"""Strict host-side validation of schema-v2 multi-service add-on Compose.

This is a policy check for *trusted repositories*, not a container sandbox.
No arbitrary host paths, ports, extra networks or elevated privileges.
"""
from __future__ import annotations

from pathlib import Path
import re


class ComposePolicyError(ValueError):
    pass


def _fail(message: str) -> None:
    raise ComposePolicyError(message)


def validate_v2(data: dict, instance: Path, info: dict, *,
                build_source: Path | None = None,
                planned_state_dirs: frozenset[str] = frozenset(),
                planned_secret_files: frozenset[str] = frozenset(),
                protect_secret_parents: bool = False) -> None:
    services = data.get("services", {})
    expected = set(info["services"])
    if set(services) != expected or info["service"] not in expected or not 1 <= len(expected) <= 8:
        _fail("Manifest/Compose service inventory mismatch (1-8 services required)")
    nets = data.get("networks", {})
    if (set(nets) != {"addons"} or
        nets["addons"].get("name") != info["network"] or
        nets["addons"].get("external") is not True):
        _fail("Only the installer-selected external private network is allowed")

    state = (instance / "state").resolve(strict=True)
    pgpassword = state / "secrets" / "pgpassword"
    managed = bool(info.get("postgres"))
    password_mounted = False
    coretoken = state / "secrets" / "coretoken"
    core_mounted = False
    core_required = bool(info.get("core_mcp_profile"))
    inventory = set(info.get("secret_files", []))
    strict_secrets = managed or core_required or "secret_files" in info
    protected = (managed or core_required or protect_secret_parents or bool(inventory)
                 or coretoken.exists() or coretoken.is_symlink())
    for name, service in services.items():
        # Compose automatically registers each service key as a DNS alias on
        # its external network. A generic key like 'mcp' would collide with
        # Switchboard Core's own service. Require namespaced v2 service keys.
        addon_id = info.get("addon_id")
        if addon_id and not name.startswith(addon_id):
            _fail(f"Service {name} must be prefixed with add-on id {addon_id}")
        expected_alias = (
            "addon-" + info["instance"] if name == info["service"]
            else "addon-" + info["instance"] + "-" + name
        )
        aliases = (service.get("networks", {}).get("addons") or {}).get("aliases", [])
        if aliases != [expected_alias]:
            _fail(f"Service {name} must use only its installer-scoped DNS alias")
        forbidden = (
            "ports", "privileged", "devices", "cap_add", "network_mode", "pid",
            "ipc", "volumes_from", "extra_hosts", "links", "secrets", "configs",
            "extends", "profiles", "network_mode", "cgroup_parent",
            "uts", "userns_mode", "sysctls", "security_opt_placeholder",
        )
        if any(service.get(key) for key in forbidden):
            _fail(f"Service {name} requests unsupported host exposure or isolation bypass")
        uid = str(service.get("user", ""))
        parts = uid.split(":")
        if len(parts) != 2 or not all(part.isdecimal() and int(part) > 0 for part in parts):
            _fail(f"Service {name} must use a non-root numeric UID:GID")
        if service.get("read_only") is not True:
            _fail(f"Service {name} must have read_only root filesystem")
        if "no-new-privileges:true" not in service.get("security_opt", []):
            _fail(f"Service {name} must set no-new-privileges")
        if "ALL" not in service.get("cap_drop", []):
            _fail(f"Service {name} must drop all capabilities")
        if set(service.get("networks", {})) != {"addons"}:
            _fail(f"Service {name} must use only private addons network")
        if service.get("entrypoint") or service.get("command") and not service.get("image") and not service.get("build"):
            _fail(f"Service {name} has an unsupported entrypoint/command")
        build = service.get("build")
        image = service.get("image")
        if bool(build) == bool(image):
            # Compose can contain both build and image, but we deliberately
            # require exactly one provenance path for easy review.
            _fail(f"Service {name} must specify exactly one of build or image")
        if build:
            context = Path(build.get("context", "")).resolve()
            if context != (build_source if build_source is not None else instance / "source").resolve():
                _fail(f"Service {name} build context must be the cloned source root")
            dockerfile = build.get("dockerfile", "Dockerfile")
            if not re.fullmatch(r"[A-Za-z0-9_./-]{1,140}", dockerfile) or dockerfile.startswith(("/", ".")) or ".." in Path(dockerfile).parts:
                _fail(f"Service {name} Dockerfile path is unsafe")
        else:
            # Full immutable image digest preferred; explicit SemVer tag is
            # allowed for official pinned upstream releases (e.g. 2.12.1-slim).
            if not re.fullmatch(r"[a-z0-9][a-z0-9./_-]*(?::[0-9]+\.[0-9]+\.[0-9]+(?:-[a-z0-9.-]+)?|@sha256:[a-f0-9]{64})", image):
                _fail(f"Service {name} must use a pinned image version or sha256 digest")
        mounts = service.get("volumes", [])
        if not mounts:
            _fail(f"Service {name} must explicitly declare state mounts")
        targets = set()
        for mount in mounts:
            if mount.get("type") != "bind" or not mount.get("source") or not mount.get("target"):
                _fail(f"Service {name} may only use explicit bind mounts")
            source = Path(mount["source"])
            if not source.is_absolute() or source.is_symlink():
                _fail(f"Service {name} has unsafe bind source")
            resolved = source.resolve(strict=False)
            if state not in resolved.parents and resolved != state:
                _fail(f"Service {name} may mount only its own add-on state")
            if protected and resolved in coretoken.parents:
                _fail(f"Service {name} must not mount a parent of a managed secret")
            if resolved == pgpassword and managed:
                password_mounted = True
            if resolved == coretoken:
                core_mounted = True
                if not core_required:
                    _fail(f"Service {name} mounts an undeclared Core credential")
            if (state / "secrets") in resolved.parents and (strict_secrets or resolved == coretoken):
                allowed = inventory | ({"pgpassword"} if managed else set()) | ({"coretoken"} if core_required else set())
                if (resolved.parent != state / "secrets" or resolved.name not in allowed
                        or source != resolved or mount.get("read_only") is not True
                        or (resolved.exists() and not resolved.is_file())):
                    _fail(f"Service {name} must mount only declared secret files directly and read-only")
            if not resolved.exists():
                planned_secret = (resolved.parent == state / "secrets"
                                  and resolved.name in planned_secret_files
                                  and resolved.name in inventory | ({"coretoken"} if core_required else set())
                                  and mount.get("read_only") is True)
                planned_directory = (resolved != state
                                     and resolved.relative_to(state).as_posix() in planned_state_dirs
                                     and (state / "secrets") not in (*resolved.parents, resolved))
                if source != resolved or not (planned_secret or planned_directory):
                    _fail(f"Service {name} mount source does not exist")
            # Check every existing ancestor (including the source) for symlinks.
            current = source
            while current != state and current != current.parent:
                if current.is_symlink():
                    _fail(f"Service {name} may not follow symlinked bind paths")
                current = current.parent
            if resolved.is_file() and mount.get("read_only") is not True:
                _fail(f"Service {name} must mount state files read-only")
            target = mount["target"]
            if not target.startswith("/") or target in targets:
                _fail(f"Service {name} has invalid or duplicate mount targets")
            targets.add(target)
        if managed:
            # A trusted package gets only file paths and non-secret parameters.
            # Reject explicit password env variables to avoid accidental env delivery.
            env = service.get("environment") or {}
            if any(key.upper() in {"PGPASSWORD", "SWITCHBOARD_ADDON_SECRET_PGPASSWORD",
                                   "SWITCHBOARD_POSTGRES_PASSWORD"} for key in env):
                _fail(f"Service {name} must use the managed PostgreSQL password file")
        if any(key.upper() == "SWITCHBOARD_ADDON_SECRET_CORETOKEN"
               for key in (service.get("environment") or {})):
            _fail(f"Service {name} must use the Core credential file")
        if service.get("env_file"):
            _fail(f"Service {name} must not use arbitrary host env_file mounts")
        if service.get("tmpfs"):
            for mount in service["tmpfs"]:
                path = mount.get("target") if isinstance(mount, dict) else str(mount).split(":")[0]
                # Permit an ephemeral tmp directory directly below a writable
                # state bind (e.g. /codex/tmp). Never hide another bind or secret.
                if path == "/tmp":
                    continue
                parent = next((m for m in mounts
                               if m["target"].rstrip("/") + "/tmp" == path
                               and not m.get("read_only")
                               and Path(m["source"]).is_dir()), None)
                if (parent is None or path in targets
                        or any(t.startswith(path + "/") for t in targets)):
                    _fail(f"Service {name} may use tmpfs only at /tmp or a writable state mount's tmp child")

    if managed and not password_mounted:
        _fail("PostgreSQL dependency requires a direct read-only pgpassword mount")
    if core_required and not core_mounted:
        _fail("Core MCP dependency requires a direct read-only coretoken mount")
