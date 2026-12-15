"""Single-instance coordination for long-lived ``kos-engine`` processes.

The engine has two long-lived roles for one instance: ``serve`` (HTTP + map) and
``mcp`` (the MCP bridge, however it is transported). Both roles must observe one
L1 binding (core, extension directory, model, DB III path and the local-only
switch) even when they are started in either order. A second process of either
role would be a second instance, so it is refused.

The shared binding record lives under the workspace's ``.kos_local/runtime``,
next to the existing DB III and settings, so it is writable even when the
engine runs in a confined workspace-only process. Machine-wide coordination is
provided by kernel objects instead of a global file: Windows named mutexes and
POSIX file locks in the per-user runtime directory. That keeps "one serve and
one mcp per terminal session" true across checkouts, while an explicit L1
conflict or a command from a different checkout is still refused rather than
silently opening a second ``human_kos_core.sqlite``.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateMutexW.restype = wintypes.HANDLE
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    _kernel32.ReleaseMutex.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _WAIT_OBJECT_0 = 0
    _WAIT_ABANDONED = 0x80
    _WAIT_TIMEOUT = 0x102
    # A Windows mutex is recursive for the thread that owns it. Track names held
    # by this process so a second role probe (or a duplicate start inside one
    # process) sees the lock as live instead of accidentally re-entering it.
    _named_mutex_registry: set[str] = set()
    _named_mutex_registry_lock = threading.Lock()
else:  # pragma: no cover - exercised by the Linux CI job
    import fcntl


ROLES = ("serve", "mcp")
_INSTANCE_FILE = "instance.json"
_REGISTRY_LOCK = "instance.lock"


class RuntimeInstanceError(RuntimeError):
    """Raised when the shared runtime cannot be used safely."""


class DuplicateRoleError(RuntimeInstanceError):
    """Raised when this role already has a live process."""


class BindingConflictError(RuntimeInstanceError):
    """Raised when an explicit option disagrees with the live instance's binding."""


class ForeignInstanceError(RuntimeInstanceError):
    """Raised when another workspace owns the live KOS instance on this session."""


class RuntimeStateError(RuntimeInstanceError):
    """Raised when the shared runtime state is missing, stale or corrupt."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _default_local_runtime_root() -> Path:
    return (Path.cwd() / ".kos_local" / "runtime").resolve()


def _machine_runtime_dir() -> Path:
    """POSIX lock directory for the machine-wide role/startup locks."""
    override = os.environ.get("KOS_MACHINE_RUNTIME_DIR")
    if override:
        return Path(override).expanduser().resolve()
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return (Path(xdg) / "human-kos").resolve()
    return (Path.home() / ".cache" / "human-kos" / "runtime").resolve()


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", value)


class _FileLock:
    """A tiny cross-platform exclusive advisory file lock held open by a handle."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh = None

    @property
    def held(self) -> bool:
        return self._fh is not None

    def acquire(self, *, wait_seconds: float = 0.0) -> bool:
        """Try to take the lock; return False when another handle owns it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + max(wait_seconds, 0.0)
        while True:
            fh = self.path.open("a+b")
            try:
                if fh.seek(0, os.SEEK_END) == 0:
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
                if os.name == "nt":
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                fh.close()
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)
                continue
            self._fh = fh
            return True

    def release(self) -> None:
        fh = self._fh
        if fh is None:
            return
        self._fh = None
        try:
            fh.seek(0)
            if os.name == "nt":
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            fh.close()


if os.name == "nt":

    class _NamedMutex:
        """Windows named mutex used as a session-wide, file-free role lock."""

        def __init__(self, name: str) -> None:
            self.name = name
            self._handle = None
            self._owned = False

        @property
        def held(self) -> bool:
            return self._owned

        def acquire(self, *, wait_seconds: float = 0.0) -> bool:
            if self._handle is not None:
                return True
            with _named_mutex_registry_lock:
                if self.name in _named_mutex_registry:
                    return False
            handle = _kernel32.CreateMutexW(None, False, self.name)
            if not handle:
                raise OSError(ctypes.get_last_error(), f"CreateMutexW failed: {self.name}")
            timeout = 0 if wait_seconds <= 0 else max(1, int(wait_seconds * 1000))
            result = _kernel32.WaitForSingleObject(handle, timeout)
            if result in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
                with _named_mutex_registry_lock:
                    _named_mutex_registry.add(self.name)
                self._handle = handle
                self._owned = True
                return True
            _kernel32.CloseHandle(handle)
            if result == _WAIT_TIMEOUT:
                return False
            raise OSError(ctypes.get_last_error(), f"WaitForSingleObject failed: {self.name}")

        def is_live(self) -> bool:
            with _named_mutex_registry_lock:
                if self.name in _named_mutex_registry:
                    return True
            probe = _NamedMutex(self.name)
            if probe.acquire():
                probe.release()
                return False
            return True

        def release(self) -> None:
            handle = self._handle
            if handle is None:
                return
            self._handle = None
            owned = self._owned
            try:
                if owned:
                    _kernel32.ReleaseMutex(handle)
            except OSError:
                pass
            finally:
                self._owned = False
                try:
                    _kernel32.CloseHandle(handle)
                except OSError:
                    pass
                if owned:
                    with _named_mutex_registry_lock:
                        _named_mutex_registry.discard(self.name)


class _MachineLocks:
    """Machine-wide role and startup locks (per session/user)."""

    def __init__(self, *, namespace: str = "HumanKOS.Engine", directory: Optional[Path] = None) -> None:
        self.namespace = namespace
        self.directory = None if os.name == "nt" else (directory or _machine_runtime_dir())

    def _new(self, part: str):
        safe = _safe_name(self.namespace)
        if os.name == "nt":
            return _NamedMutex(f"Local\\{safe}.{part}")
        assert self.directory is not None
        return _FileLock(self.directory / f"{safe}.{part}.lock")

    def startup(self):
        return self._new("startup")

    def role(self, role: str):
        return self._new(role)


def _machine_acquire(lock: Any, *, wait_seconds: float = 0.0, what: str = "machine lock") -> bool:
    try:
        return bool(lock.acquire(wait_seconds=wait_seconds))
    except OSError as exc:
        raise RuntimeStateError(f"无法获取{what}：{exc}") from exc


def _machine_is_live(lock: Any, *, what: str = "machine lock") -> bool:
    try:
        if hasattr(lock, "is_live"):
            return bool(lock.is_live())
        # POSIX file locks have no explicit probe; reuse the short acquire/release.
        if lock.acquire():
            lock.release()
            return False
        return True
    except OSError as exc:
        raise RuntimeStateError(f"无法探测{what}：{exc}") from exc


def _acquire_blocking(path: Path, *, wait_seconds: float = 15.0, what: str = "runtime lock") -> _FileLock:
    lock = _FileLock(path)
    if not lock.acquire(wait_seconds=wait_seconds):
        raise RuntimeStateError(f"等待 {what} 超时（{path}）")
    return lock


def _role_is_live(lock_path: Path) -> bool:
    """Probe a workspace-local role lock (local registry lock must be held)."""
    probe = _FileLock(lock_path)
    if probe.acquire():
        probe.release()
        return False
    return True


@dataclass(frozen=True)
class InstanceBinding:
    """The shared L1/DB III selection for one live KOS instance."""

    core_path: Path
    ext_dir: Optional[Path]
    model_dir: Optional[Path]
    bridge_db_path: Path
    allow_local_only: bool = False

    def to_json(self) -> Dict[str, Any]:
        return {
            "core_path": str(self.core_path),
            "ext_dir": str(self.ext_dir) if self.ext_dir is not None else None,
            "model_dir": str(self.model_dir) if self.model_dir is not None else None,
            "bridge_db_path": str(self.bridge_db_path),
            "allow_local_only": self.allow_local_only,
        }

    @classmethod
    def from_json(cls, data: Dict[str, Any]) -> "InstanceBinding":
        try:
            core = Path(str(data["core_path"])).resolve()
            bridge = Path(str(data["bridge_db_path"])).resolve()
            ext = data.get("ext_dir")
            model = data.get("model_dir")
            allow = data.get("allow_local_only", False)
            return cls(
                core_path=core,
                ext_dir=Path(str(ext)).resolve() if ext else None,
                model_dir=Path(str(model)).resolve() if model else None,
                bridge_db_path=bridge,
                allow_local_only=bool(allow),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeStateError(f"共享实例的 L1 绑定格式无效：{exc}") from exc


@dataclass(frozen=True)
class ExplicitSelection:
    """Which parts of a command's binding were explicitly requested by the caller."""

    core_path: bool = False
    ext_dir: bool = False
    model_dir: bool = False
    bridge_db_path: bool = False
    allow_local_only: bool = False


@dataclass(frozen=True)
class InstanceSnapshot:
    """A coherent read of the live instance record."""

    instance_id: str
    revision: int
    binding: InstanceBinding
    roles: Dict[str, Any]

    def to_json(self) -> Dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "revision": self.revision,
            "binding": self.binding.to_json(),
            "roles": self.roles,
        }

    @classmethod
    def from_state(cls, state: Dict[str, Any]) -> "InstanceSnapshot":
        instance_id = state.get("instance_id")
        revision = state.get("revision")
        roles = state.get("roles")
        if not isinstance(instance_id, str) or not instance_id:
            raise RuntimeStateError("共享实例状态缺少 instance_id")
        if not isinstance(revision, int) or revision < 1:
            raise RuntimeStateError("共享实例状态缺少有效的 revision")
        if not isinstance(roles, dict):
            raise RuntimeStateError("共享实例状态缺少 roles")
        binding_data = state.get("binding")
        if not isinstance(binding_data, dict):
            raise RuntimeStateError("共享实例状态缺少 binding")
        return cls(
            instance_id=instance_id,
            revision=revision,
            binding=InstanceBinding.from_json(binding_data),
            roles=roles,
        )


def _read_state(path: Path) -> Optional[Dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _write_state(path: Path, state: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _state_dict(snapshot: InstanceSnapshot, updated_at: Optional[str] = None) -> Dict[str, Any]:
    return {
        "instance_id": snapshot.instance_id,
        "revision": snapshot.revision,
        "binding": snapshot.binding.to_json(),
        "roles": snapshot.roles,
        "updated_at": updated_at or _utc_now(),
    }


def _display(value: Any) -> str:
    return str(value) if value is not None else "（未设置）"


def _binding_conflict(
    name: str,
    explicit: bool,
    claimed: Any,
    bound: Any,
) -> None:
    if explicit and claimed != bound:
        raise BindingConflictError(
            f"当前实例已绑定 {name}={_display(bound)}，本命令显式指定了 {_display(claimed)}。"
            "同一实例的 serve 与 mcp 必须使用同一份 L1 绑定；"
            "请改用相同路径，或先停止当前实例再以新绑定启动。"
        )


def _merge_explicit(binding: InstanceBinding, local: InstanceBinding, explicit: ExplicitSelection) -> InstanceBinding:
    """Adopt a live binding while refusing silently divergent explicit options."""
    _binding_conflict("core_path", explicit.core_path, local.core_path, binding.core_path)
    _binding_conflict("ext_dir", explicit.ext_dir, local.ext_dir, binding.ext_dir)
    _binding_conflict("model_dir", explicit.model_dir, local.model_dir, binding.model_dir)
    _binding_conflict("bridge_db_path", explicit.bridge_db_path, local.bridge_db_path, binding.bridge_db_path)
    if explicit.allow_local_only and not binding.allow_local_only:
        raise BindingConflictError(
            "当前实例未启用 --allow-local-only；"
            "本命令的 --allow-local-only 与共享绑定冲突。"
            "请先停止当前实例，再用相同绑定重新启动。"
        )
    return binding


class InstanceLease:
    """Holds one local role lock plus its machine-wide role lock for this process."""

    def __init__(
        self,
        *,
        runtime_root: Path,
        role: str,
        instance_id: str,
        role_lock: _FileLock,
        machine_role_lock: Any,
        joined: bool,
    ) -> None:
        self.runtime_root = runtime_root
        self.role = role
        self.instance_id = instance_id
        self.joined = joined
        self._role_lock = role_lock
        self._machine_role_lock = machine_role_lock
        self._closed = False
        self._close_lock = threading.Lock()
        self._instance_path = runtime_root / _INSTANCE_FILE

    @property
    def closed(self) -> bool:
        return self._closed

    def current_snapshot(self) -> InstanceSnapshot:
        """Read the live binding, serialized against rebind writers."""
        if self._closed:
            raise RuntimeStateError("当前实例租约已关闭")
        registry = _acquire_blocking(
            self.runtime_root / _REGISTRY_LOCK, what="instance registry lock"
        )
        try:
            raw = _read_state(self._instance_path)
            if raw is None:
                raise RuntimeStateError("共享实例记录已不存在")
            snapshot = InstanceSnapshot.from_state(raw)
            if snapshot.instance_id != self.instance_id:
                raise RuntimeStateError("共享实例记录已被另一个实例替换")
            return snapshot
        finally:
            registry.release()

    def update_binding(
        self,
        core_path: Path | str,
        ext_dir: Optional[Path | str],
        allow_local_only: bool,
    ) -> InstanceSnapshot:
        """Publish a runtime rebind so the other local role can follow it."""
        if self._closed:
            raise RuntimeStateError("当前实例租约已关闭")
        registry = _acquire_blocking(
            self.runtime_root / _REGISTRY_LOCK, what="instance registry lock"
        )
        try:
            raw = _read_state(self._instance_path)
            if raw is None:
                raise RuntimeStateError("共享实例记录已不存在，无法发布运行时重绑")
            current = InstanceSnapshot.from_state(raw)
            if current.instance_id != self.instance_id:
                raise RuntimeStateError("共享实例记录已被另一个实例替换，拒绝发布运行时重绑")
            new_binding = InstanceBinding(
                core_path=Path(core_path).resolve(),
                ext_dir=Path(ext_dir).resolve() if ext_dir is not None else None,
                model_dir=current.binding.model_dir,
                bridge_db_path=current.binding.bridge_db_path,
                allow_local_only=bool(allow_local_only),
            )
            updated = InstanceSnapshot(
                instance_id=current.instance_id,
                revision=current.revision + 1,
                binding=new_binding,
                roles=current.roles,
            )
            _write_state(self._instance_path, _state_dict(updated))
            return updated
        finally:
            registry.release()

    def close(self) -> None:
        """Release both role locks and remove the shared record once no role remains."""
        with self._close_lock:
            if self._closed:
                return
            registry = _acquire_blocking(
                self.runtime_root / _REGISTRY_LOCK, what="instance registry lock"
            )
            try:
                self._closed = True
                try:
                    self._role_lock.release()
                finally:
                    self._machine_role_lock.release()
                raw = _read_state(self._instance_path)
                if raw is None:
                    return
                try:
                    snapshot = InstanceSnapshot.from_state(raw)
                except RuntimeStateError:
                    return
                if snapshot.instance_id != self.instance_id:
                    return
                roles = dict(snapshot.roles)
                roles.pop(self.role, None)
                # Roles left by a crashed process must not keep the instance alive.
                for name in list(roles):
                    if name not in ROLES or not _role_is_live(self.runtime_root / f"{name}.lock"):
                        roles.pop(name, None)
                if not roles:
                    try:
                        self._instance_path.unlink()
                    except FileNotFoundError:
                        pass
                    return
                updated = InstanceSnapshot(
                    instance_id=snapshot.instance_id,
                    revision=snapshot.revision,
                    binding=snapshot.binding,
                    roles=roles,
                )
                _write_state(self._instance_path, _state_dict(updated))
            finally:
                registry.release()

    def __enter__(self) -> "InstanceLease":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class RuntimeInstance:
    """Startup coordinator for the machine-wide KOS singleton."""

    def __init__(
        self,
        runtime_root: Optional[Path] = None,
        *,
        machine_namespace: str = "HumanKOS.Engine",
        machine_dir: Optional[Path] = None,
    ) -> None:
        self.runtime_root = Path(runtime_root).resolve() if runtime_root is not None else _default_local_runtime_root()
        self.instance_path = self.runtime_root / _INSTANCE_FILE
        self.registry_path = self.runtime_root / _REGISTRY_LOCK
        self.machine = _MachineLocks(namespace=machine_namespace, directory=machine_dir)

    def _lock_path(self, role: str) -> Path:
        return self.runtime_root / f"{role}.lock"

    def join(
        self,
        role: str,
        local_binding: InstanceBinding,
        explicit: Optional[ExplicitSelection] = None,
        *,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> tuple[InstanceLease, InstanceSnapshot]:
        """Join (or create) the one live instance, returning the shared binding.

        The machine-wide startup lock serializes role admission across checkouts.
        Within that critical section the workspace-local registry lock guards the
        binding record and the local role locks prove which roles truly belong to
        this workspace. A live role mutex without a matching local role lock means
        another checkout owns the instance, so this command is refused instead of
        borrowing an unrelated core database.
        """
        if role not in ROLES:
            raise ValueError(f"unknown KOS role: {role}")
        explicit = explicit or ExplicitSelection()

        startup = self.machine.startup()
        if not _machine_acquire(startup, wait_seconds=15.0, what="机器级启动锁"):
            raise RuntimeStateError("等待机器级 KOS 启动锁超时")
        try:
            registry = _acquire_blocking(self.registry_path, what="instance registry lock")
            try:
                lease, snapshot = self._join_locked(role, local_binding, explicit, metadata or {})
                return lease, snapshot
            finally:
                registry.release()
        finally:
            startup.release()

    def _join_locked(
        self,
        role: str,
        local_binding: InstanceBinding,
        explicit: ExplicitSelection,
        metadata: Dict[str, Any],
    ) -> tuple[InstanceLease, InstanceSnapshot]:
        raw = _read_state(self.instance_path)
        local_live = {name: _role_is_live(self._lock_path(name)) for name in ROLES}
        if local_live.get(role):
            owner = (raw or {}).get("roles", {}).get(role, {}) if isinstance(raw, dict) else {}
            pid = owner.get("pid") if isinstance(owner, dict) else None
            suffix = f"（pid {pid}）" if pid else ""
            raise DuplicateRoleError(
                f"已有 kos-engine {role} 进程在运行{suffix}；"
                "同一台机器只允许一个 KOS 实例。请先停止它再启动。"
            )

        machine_role = self.machine.role(role)
        if not _machine_acquire(machine_role, what=f"机器级 {role} 锁"):
            raise DuplicateRoleError(
                f"已有 kos-engine {role} 进程在运行；同一台机器只允许一个 KOS 实例。"
                "若它属于另一个工作区，请先停止它；本工作区不能加入那个实例。"
            )

        try:
            other = "mcp" if role == "serve" else "serve"
            other_machine_live = _machine_is_live(
                self.machine.role(other), what=f"机器级 {other} 锁"
            )
            if local_live.get(other) and not other_machine_live:
                # A workspace process without its machine lock is an old or broken
                # coordinator; never silently mix it with a new instance.
                raise RuntimeStateError(
                    f"本工作区存在未持有机器级角色锁的 {other} kos-engine 进程；"
                    "请先停止该进程再启动新的角色。"
                )

            if other_machine_live:
                if not local_live.get(other):
                    raise ForeignInstanceError(
                        f"已有另一个 KOS 实例的 {other} 进程在运行；"
                        "同一台机器只允许一个 KOS 实例，且 serve 与 mcp 必须来自同一个工作区。"
                        "请先停止那个实例，或在本工作区启动它的另一个角色。"
                    )
                if raw is None:
                    raise RuntimeStateError(
                        "检测到本工作区的活动角色，但共享实例记录缺失或损坏；"
                        "请先停止该工作区的 kos-engine serve/mcp 进程。"
                    )
                try:
                    current = InstanceSnapshot.from_state(raw)
                except RuntimeStateError as exc:
                    raise RuntimeStateError(
                        f"共享实例记录损坏：{exc}；请先停止该工作区的 kos-engine serve/mcp 进程。"
                    ) from exc
                if other not in current.roles:
                    raise RuntimeStateError(
                        f"本工作区的 {other} 角色缺少可用的共享绑定记录；"
                        "请先停止该工作区的 kos-engine serve/mcp 进程。"
                    )
                binding = _merge_explicit(current.binding, local_binding, explicit)
                instance_id = current.instance_id
                revision = current.revision
                joined = True
                active_metadata = {
                    name: current.roles.get(name) or {}
                    for name in ROLES
                    if local_live.get(name)
                }
            else:
                if any(local_live.values()):
                    # Our own role is not live (checked above) and the other local
                    # role was proven inconsistent above.
                    raise RuntimeStateError(
                        "本工作区存在无法确认的本地 KOS 角色锁；请先停止相关进程。"
                    )
                binding = local_binding
                instance_id = uuid.uuid4().hex
                revision = 1
                joined = False
                active_metadata = {}

            local_role = _FileLock(self._lock_path(role))
            if not local_role.acquire():
                owner = (raw or {}).get("roles", {}).get(role, {}) if isinstance(raw, dict) else {}
                pid = owner.get("pid") if isinstance(owner, dict) else None
                suffix = f"（pid {pid}）" if pid else ""
                raise DuplicateRoleError(
                    f"已有 kos-engine {role} 进程在运行{suffix}；"
                    "同一台机器只允许一个 KOS 实例。请先停止它再启动。"
                )

            try:
                owner_meta = dict(active_metadata)
                owner_meta[role] = {
                    "pid": os.getpid(),
                    "started_at": _utc_now(),
                    **metadata,
                }
                snapshot = InstanceSnapshot(
                    instance_id=instance_id,
                    revision=revision,
                    binding=binding,
                    roles=owner_meta,
                )
                _write_state(self.instance_path, _state_dict(snapshot))
            except Exception:
                local_role.release()
                raise

            lease = InstanceLease(
                runtime_root=self.runtime_root,
                role=role,
                instance_id=instance_id,
                role_lock=local_role,
                machine_role_lock=machine_role,
                joined=joined,
            )
            return lease, snapshot
        except Exception:
            machine_role.release()
            raise


class RefreshingWorkspace:
    """MCP-side workspace handle that follows runtime rebinds by another role."""

    def __init__(
        self,
        lease: InstanceLease,
        *,
        opener: Optional[Callable[[InstanceBinding], Any]] = None,
    ) -> None:
        self._lease = lease
        self._opener = opener or _open_workspace
        self._lock = threading.RLock()
        snapshot = lease.current_snapshot()
        self._revision = snapshot.revision
        self._workspace = self._opener(snapshot.binding)

    def _refresh(self) -> None:
        snapshot = self._lease.current_snapshot()
        if snapshot.revision == self._revision:
            return
        with self._lock:
            snapshot = self._lease.current_snapshot()
            if snapshot.revision == self._revision:
                return
            new_workspace = self._opener(snapshot.binding)
            previous = self._workspace
            self._workspace = new_workspace
            self._revision = snapshot.revision
            try:
                previous.close()
            except Exception:
                pass

    def get(self) -> Any:
        self._refresh()
        return self._workspace

    def close(self) -> None:
        with self._lock:
            workspace = getattr(self, "_workspace", None)
            if workspace is not None:
                self._workspace = None
                workspace.close()

    def __getattr__(self, name: str) -> Any:
        self._refresh()
        return getattr(self._workspace, name)

    def __enter__(self) -> "RefreshingWorkspace":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _open_workspace(binding: InstanceBinding) -> Any:
    from kos_engine.core.workspace import KosWorkspace

    return KosWorkspace.open_workspace(
        binding.core_path,
        binding.ext_dir,
        model_dir=binding.model_dir,
        allow_local_only=binding.allow_local_only,
    )
