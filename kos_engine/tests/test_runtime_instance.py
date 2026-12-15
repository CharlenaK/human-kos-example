"""Machine-wide single-instance and shared L1 binding contracts for serve + mcp."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest

from kos_engine.runtime_instance import (
    BindingConflictError,
    DuplicateRoleError,
    ExplicitSelection,
    ForeignInstanceError,
    InstanceBinding,
    InstanceLease,
    RefreshingWorkspace,
    RuntimeInstance,
    RuntimeStateError,
)


def _binding(root: Path, name: str, *, allow_local_only: bool = False) -> InstanceBinding:
    root.mkdir(parents=True, exist_ok=True)
    core = root / f"{name}_core.sqlite"
    core.write_bytes(b"")
    ext = root / f"{name}_ext"
    ext.mkdir(exist_ok=True)
    return InstanceBinding(
        core_path=core,
        ext_dir=ext,
        model_dir=None,
        bridge_db_path=root / "personal_bridge.sqlite",
        allow_local_only=allow_local_only,
    )


@pytest.fixture()
def runtime_factory(tmp_path: Path) -> Callable[[str], RuntimeInstance]:
    """Create workspaces that share one unique machine-lock namespace per test."""
    namespace = f"HumanKOS.Test.{uuid.uuid4().hex}"
    machine_dir = tmp_path / "machine"

    def make(name: str) -> RuntimeInstance:
        return RuntimeInstance(
            tmp_path / name / ".kos_local" / "runtime",
            machine_namespace=namespace,
            machine_dir=machine_dir,
        )

    return make


def _serve(rt: RuntimeInstance, binding: InstanceBinding, *, explicit: bool = True) -> tuple[InstanceLease, Any]:
    return rt.join(
        "serve",
        binding,
        ExplicitSelection(core_path=explicit),
        metadata={"host": "0.0.0.0", "port": 8787},
    )


def _mcp(rt: RuntimeInstance, binding: InstanceBinding, *, explicit: bool = False) -> tuple[InstanceLease, Any]:
    return rt.join(
        "mcp",
        binding,
        ExplicitSelection(core_path=explicit),
        metadata={"transport": "streamable-http", "host": "127.0.0.1", "port": 8788},
    )


def _simulate_crash(lease: InstanceLease) -> None:
    """Drop both locks but leave the on-disk record, like a killed process."""
    lease._role_lock.release()
    lease._machine_role_lock.release()
    lease._closed = True


def test_second_serve_is_refused_and_same_mcp_is_allowed(
    tmp_path: Path, runtime_factory: Callable[[str], RuntimeInstance]
) -> None:
    rt = runtime_factory("workspace")
    release = _binding(tmp_path / "data", "release")
    out = _binding(tmp_path / "data", "out")
    serve = None
    mcp = None
    try:
        serve, serve_snapshot = _serve(rt, release)
        assert serve.joined is False

        with pytest.raises(DuplicateRoleError, match="serve"):
            _serve(rt, out)
        # The refused call must not have replaced the live binding.
        assert rt.instance_path.exists()
        current = serve.current_snapshot()
        assert current.binding.core_path == release.core_path

        mcp, mcp_snapshot = _mcp(rt, out)
        assert mcp.joined is True
        assert mcp_snapshot.instance_id == serve_snapshot.instance_id
        assert mcp_snapshot.binding == release

        # A second MCP role is also a second instance.
        with pytest.raises(DuplicateRoleError, match="mcp"):
            _mcp(rt, release)
    finally:
        if mcp is not None:
            mcp.close()
        if serve is not None:
            serve.close()

    # A clean shutdown removes the live instance record, not the repository setting.
    assert not rt.instance_path.exists()


def test_mcp_started_first_defines_binding_and_serve_adopts_it(
    tmp_path: Path, runtime_factory: Callable[[str], RuntimeInstance]
) -> None:
    rt = runtime_factory("workspace")
    release = _binding(tmp_path / "data", "release")
    out = _binding(tmp_path / "data", "out", allow_local_only=True)
    mcp = None
    serve = None
    try:
        mcp, mcp_snapshot = _mcp(rt, out, explicit=True)
        assert mcp.joined is False

        # serve has no explicit options of its own; it must adopt mcp's binding
        serve, serve_snapshot = _serve(rt, release, explicit=False)
        assert serve.joined is True
        assert serve_snapshot.instance_id == mcp_snapshot.instance_id
        assert serve_snapshot.binding.core_path == out.core_path
        assert serve_snapshot.binding.ext_dir == out.ext_dir
        assert serve_snapshot.binding.allow_local_only is True
    finally:
        if serve is not None:
            serve.close()
        if mcp is not None:
            mcp.close()


def test_explicit_conflicting_binding_is_refused(
    tmp_path: Path, runtime_factory: Callable[[str], RuntimeInstance]
) -> None:
    rt = runtime_factory("workspace")
    release = _binding(tmp_path / "data", "release")
    out = _binding(tmp_path / "data", "out", allow_local_only=True)
    serve = None
    mcp = None
    try:
        serve, _ = _serve(rt, release)

        with pytest.raises(BindingConflictError) as exc_info:
            _mcp(rt, out, explicit=True)
        message = str(exc_info.value)
        assert str(release.core_path) in message
        assert str(out.core_path) in message

        # Same core, but an explicitly different extension root is also a different L1 view.
        with pytest.raises(BindingConflictError, match="ext_dir"):
            rt.join(
                "mcp",
                InstanceBinding(
                    core_path=release.core_path,
                    ext_dir=out.ext_dir,
                    model_dir=None,
                    bridge_db_path=release.bridge_db_path,
                ),
                ExplicitSelection(core_path=True, ext_dir=True),
            )

        # Joining without explicit options adopts the live binding.
        mcp, snapshot = _mcp(rt, release)
        assert snapshot.binding.core_path == release.core_path
        assert snapshot.binding.allow_local_only is False
    finally:
        if mcp is not None:
            mcp.close()
        if serve is not None:
            serve.close()


def test_runtime_rebind_is_visible_to_other_role(
    tmp_path: Path, runtime_factory: Callable[[str], RuntimeInstance]
) -> None:
    rt = runtime_factory("workspace")
    release = _binding(tmp_path / "data", "release")
    out = _binding(tmp_path / "data", "out")
    created: List[Any] = []

    class FakeWorkspace:
        def __init__(self, binding: InstanceBinding) -> None:
            self.binding = binding
            self.closed = False

        def get_meta(self) -> Dict[str, str]:
            return {"core": str(self.binding.core_path)}

        def close(self) -> None:
            self.closed = True

    def opener(binding: InstanceBinding) -> FakeWorkspace:
        workspace = FakeWorkspace(binding)
        created.append(workspace)
        return workspace

    serve = None
    mcp = None
    refreshing = None
    try:
        serve, _ = _serve(rt, release)
        mcp, snapshot = _mcp(rt, release)
        refreshing = RefreshingWorkspace(mcp, opener=opener)
        assert refreshing.get_meta() == {"core": str(release.core_path)}

        updated = serve.update_binding(out.core_path, out.ext_dir, False)
        assert updated.revision == snapshot.revision + 1
        assert updated.binding.core_path == out.core_path

        # The MCP role sees the new core without a restart and closes the old view.
        assert refreshing.get_meta() == {"core": str(out.core_path)}
        assert len([w for w in created if not w.closed]) == 1
        assert created[-1].binding.core_path == out.core_path
    finally:
        if refreshing is not None:
            refreshing.close()
        if mcp is not None:
            mcp.close()
        if serve is not None:
            serve.close()


def test_stale_record_without_live_role_is_replaced(
    tmp_path: Path, runtime_factory: Callable[[str], RuntimeInstance]
) -> None:
    rt = runtime_factory("workspace")
    release = _binding(tmp_path / "data", "release")
    out = _binding(tmp_path / "data", "out")
    serve = None
    try:
        serve, old = _serve(rt, release)
        _simulate_crash(serve)

        replacer, snapshot = _serve(rt, out)
        assert snapshot.instance_id != old.instance_id
        assert snapshot.binding.core_path == out.core_path
        replacer.close()
    finally:
        if serve is not None and not serve.closed:
            serve.close()


def test_closed_lease_cannot_read_or_write_binding(
    tmp_path: Path, runtime_factory: Callable[[str], RuntimeInstance]
) -> None:
    rt = runtime_factory("workspace")
    serve = None
    try:
        serve, snapshot = _serve(rt, _binding(tmp_path / "data", "release"))
        serve.close()
        with pytest.raises(RuntimeStateError, match="已关闭"):
            serve.current_snapshot()
        with pytest.raises(RuntimeStateError, match="已关闭"):
            serve.update_binding(snapshot.binding.core_path, snapshot.binding.ext_dir, False)
    finally:
        if serve is not None and not serve.closed:
            serve.close()


def test_another_workspace_cannot_start_a_second_instance(
    tmp_path: Path, runtime_factory: Callable[[str], RuntimeInstance]
) -> None:
    first_workspace = runtime_factory("a")
    second_workspace = runtime_factory("b")
    release = _binding(tmp_path / "data", "release")
    out = _binding(tmp_path / "data", "out")
    serve = None
    mcp = None
    try:
        serve, _ = _serve(first_workspace, release)

        # Same role anywhere is a duplicate.
        with pytest.raises(DuplicateRoleError, match="serve"):
            _serve(second_workspace, out)

        # The other role exists in another checkout, so this checkout cannot join it.
        with pytest.raises(ForeignInstanceError, match="另一个 KOS 实例"):
            _mcp(second_workspace, out)

        # The matching role in the owning checkout still joins the same instance.
        mcp, snapshot = _mcp(first_workspace, out)
        assert snapshot.binding.core_path == release.core_path
    finally:
        if mcp is not None:
            mcp.close()
        if serve is not None:
            serve.close()
