"""Architecture Fitness Functions (DEC-002, ADR-003, EVALS §2.1, SIMP-001..005)."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

from photo_library_agent.agent.tools import AGENT_TOOL_SCHEMAS, ALLOWED_AGENT_TOOLS
from photo_library_agent.cli.app import app
from photo_library_agent.tools.exiftool_adapter import (
    ExifToolBatchAdapter,
    ExifToolDisallowedMutationError,
)
from photo_library_agent.tools.fs_tx import ReadOnlyArchiveFS

REPO_ROOT = Path(__file__).resolve().parents[2]
PKG_ROOT = REPO_ROOT / "src" / "photo_library_agent"


def _collect_imports(py_file: Path) -> tuple[set[str], set[tuple[str, str]]]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    imported: set[str] = set()
    imported_names: set[tuple[str, str]] = set()
    rel_parts = (
        py_file.relative_to(PKG_ROOT.parent).parts[:-1]
        if py_file.is_relative_to(PKG_ROOT.parent)
        else py_file.relative_to(REPO_ROOT).parts[:-1]
    )

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                base = rel_parts[: len(rel_parts) - node.level + 1]
                full_mod = ".".join((*base, mod)) if mod else ".".join(base)
            else:
                full_mod = mod
            imported.add(full_mod)
            for alias in node.names:
                imported_names.add((full_mod, alias.name))
    return imported, imported_names


def _collect_call_methods(py_file: Path) -> tuple[set[tuple[str, str]], set[str]]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    named_calls: set[tuple[str, str]] = set()
    attr_methods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            attr_methods.add(node.func.attr)
            if isinstance(node.func.value, ast.Name):
                named_calls.add((node.func.value.id, node.func.attr))
    return named_calls, attr_methods


def _assert_ui_or_agent_boundary(
    py_files: list[Path],
    *,
    layer_label: str,
    forbidden_prefixes: tuple[str, ...],
) -> None:
    """Assert UI/Agent layer uses only Core/Guardrails and performs zero FS writes."""
    forbidden_os_calls = {("os", "unlink"), ("os", "remove"), ("os", "replace"), ("os", "link")}
    forbidden_methods = {"unlink", "rmdir", "replace", "rename", "write_bytes", "write_text"}

    assert py_files, f"No python files found for {layer_label}"
    for py_file in py_files:
        imports, imported_names = _collect_imports(py_file)
        for imp in imports:
            for prefix in forbidden_prefixes:
                assert not (imp == prefix or imp.startswith(f"{prefix}.")), (
                    f"{layer_label}/{py_file.name} illegally imports {imp}"
                )
        for mod, name in imported_names:
            for prefix in forbidden_prefixes:
                assert not (mod == prefix or mod.startswith(f"{prefix}.")), (
                    f"{layer_label}/{py_file.name} illegally imports {name} from {mod}"
                )
        named_calls, attr_methods = _collect_call_methods(py_file)
        overlap = named_calls & forbidden_os_calls
        assert not overlap, (
            f"{layer_label}/{py_file.name} illegally calls OS mutation primitive: {overlap}"
        )
        method_overlap = attr_methods & forbidden_methods
        assert not method_overlap, (
            f"{layer_label}/{py_file.name} illegally invokes mutating FS method(s): "
            f"{method_overlap}"
        )


def test_cli_import_boundary() -> None:
    """CLI must communicate strictly via PhotoLibraryCore, Agent & Guardrails/Errors (ADR-003)."""
    _assert_ui_or_agent_boundary(
        sorted((PKG_ROOT / "cli").glob("*.py")),
        layer_label="cli",
        forbidden_prefixes=(
            "os",
            "sqlite3",
            "subprocess",
            "shutil",
            "photo_library_agent.db",
            "photo_library_agent.tools",
            "photo_library_agent.pipeline",
        ),
    )


def test_agent_import_boundary_and_zero_delete_tools() -> None:
    """M1.2 agent/ must touch only Core, Contracts, Errors, Guardrails & LocalModelProvider."""
    _assert_ui_or_agent_boundary(
        sorted((PKG_ROOT / "agent").glob("*.py")),
        layer_label="agent",
        forbidden_prefixes=(
            "os",
            "sqlite3",
            "subprocess",
            "shutil",
            "photo_library_agent.cli",
            "photo_library_agent.db",
            "photo_library_agent.pipeline",
            "photo_library_agent.tools.fs_tx",
            "photo_library_agent.tools.exiftool_adapter",
            "photo_library_agent.tools.media_decoder",
            "photo_library_agent.tools.magic_bytes",
            "photo_library_agent.tools.video_adapter",
            "photo_library_agent.tools._proc",
        ),
    )
    forbidden_tool_verbs = ("delete", "unlink", "remove", "rm", "shell", "exec_cmd", "rmdir")
    for tool_name in ALLOWED_AGENT_TOOLS:
        for verb in forbidden_tool_verbs:
            assert verb not in tool_name.lower(), (
                f"Forbidden delete/shell tool exposed: {tool_name}"
            )
    assert len(AGENT_TOOL_SCHEMAS) == len(ALLOWED_AGENT_TOOLS) == 8


def test_layered_dependency_dag() -> None:
    """Enforce acyclic layered boundaries across db, tools, guardrails, and pipeline."""
    for py_file in (PKG_ROOT / "db").glob("*.py"):
        imports, _ = _collect_imports(py_file)
        for imp in imports:
            assert not imp.startswith(
                (
                    "photo_library_agent.cli",
                    "photo_library_agent.agent",
                    "photo_library_agent.core",
                    "photo_library_agent.guardrails",
                    "photo_library_agent.pipeline",
                    "photo_library_agent.tools",
                )
            ), f"db/{py_file.name} violates layer boundary importing {imp}"

    for py_file in (PKG_ROOT / "tools").glob("*.py"):
        imports, _ = _collect_imports(py_file)
        for imp in imports:
            assert not imp.startswith(
                (
                    "photo_library_agent.cli",
                    "photo_library_agent.agent",
                    "photo_library_agent.core",
                    "photo_library_agent.guardrails",
                    "photo_library_agent.pipeline",
                    "photo_library_agent.db",
                )
            ), f"tools/{py_file.name} violates layer boundary importing {imp}"

    for py_file in (PKG_ROOT / "guardrails").glob("*.py"):
        imports, _ = _collect_imports(py_file)
        for imp in imports:
            assert not imp.startswith(
                (
                    "photo_library_agent.cli",
                    "photo_library_agent.agent",
                    "photo_library_agent.core",
                    "photo_library_agent.pipeline",
                    "photo_library_agent.tools",
                )
            ), f"guardrails/{py_file.name} violates layer boundary importing {imp}"

    for py_file in (PKG_ROOT / "pipeline").glob("*.py"):
        imports, _ = _collect_imports(py_file)
        for imp in imports:
            assert not imp.startswith(
                (
                    "photo_library_agent.cli",
                    "photo_library_agent.agent",
                    "photo_library_agent.core",
                )
            ), f"pipeline/{py_file.name} violates layer boundary importing {imp}"


def test_readonly_archive_fs_exposes_zero_mutating_methods() -> None:
    """ReadOnlyArchiveFS must expose zero write/move/unlink methods (DEC-004)."""
    public_methods = [
        name
        for name, _ in inspect.getmembers(ReadOnlyArchiveFS, predicate=inspect.isfunction)
        if not name.startswith("_")
    ]
    forbidden_verbs = (
        "write",
        "unlink",
        "remove",
        "delete",
        "rmdir",
        "mkdir",
        "move",
        "link",
        "replace",
        "rename",
        "copy",
    )
    for method_name in public_methods:
        for verb in forbidden_verbs:
            assert verb not in method_name.lower(), (
                f"ReadOnlyArchiveFS exposes mutating method {method_name!r}"
            )


def test_stage4_evals_and_imports() -> None:
    """Verify Stage 3/4 modules, CLI commands, and clean scripts/run_evals.py boundaries."""
    eval_script = REPO_ROOT / "scripts" / "run_evals.py"
    assert eval_script.exists(), "Expected Stage 4 scripts/run_evals.py"

    eval_imports, _eval_names = _collect_imports(eval_script)
    forbidden_eval_prefixes = (
        "sqlite3",
        "photo_library_agent.db",
        "photo_library_agent.pipeline.stage8_execute",
    )
    for mod in eval_imports:
        for prefix in forbidden_eval_prefixes:
            assert mod != prefix and not mod.startswith(f"{prefix}."), (
                f"scripts/run_evals.py imported forbidden module {mod!r}"
            )
    eval_text = eval_script.read_text(encoding="utf-8")
    assert "validate_loopback_http_url" in eval_text
    assert "unload_model" in eval_text

    required_stage3 = [
        PKG_ROOT / "tools" / "vlm_provider.py",
        PKG_ROOT / "pipeline" / "stage6_variants_bursts.py",
        PKG_ROOT / "pipeline" / "stage7_quality.py",
        PKG_ROOT / "agent" / "__init__.py",
        PKG_ROOT / "agent" / "tools.py",
        PKG_ROOT / "agent" / "executor.py",
    ]
    for path in required_stage3:
        assert path.exists(), f"Expected Stage 3 module missing: {path}"

    schema_text = (PKG_ROOT / "db" / "schema.py").read_text(encoding="utf-8")
    assert "preference_memory" in schema_text

    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "ffmpeg" in ci_text.lower()

    cmd_names = {
        cmd.name or (cmd.callback.__name__ if cmd.callback else "")
        for cmd in app.registered_commands
    }
    group_names = {grp.name or "" for grp in app.registered_groups}
    assert "prefs" in group_names
    assert "chat" in cmd_names


def test_exiftool_blocks_direct_write_on_non_mutated_media(tmp_path: Path) -> None:
    """ExifToolBatchAdapter must reject direct writes onto RAW and .avi/.mpg/.mpeg binaries."""
    adapter = ExifToolBatchAdapter()
    for ext in (".cr2", ".nef", ".arw", ".dng", ".avi", ".mpg", ".mpeg"):
        dummy = tmp_path / f"sample{ext}"
        dummy.write_bytes(b"stub")
        with pytest.raises(ExifToolDisallowedMutationError):
            adapter.write_tags_staged(dummy, {"XMP:DateCreated": "2026:12:01 10:00:00"})
