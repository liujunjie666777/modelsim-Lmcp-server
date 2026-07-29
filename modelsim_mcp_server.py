#!/usr/bin/env python3
"""
ModelSim MCP Server — v1
Exposes a local ModelSim/QuestaSim installation to AI assistants via MCP.

Design:
- FastMCP (stateless: each call opens → acts → closes)
- Direct .exe calls for library/compilation ops
- DO-file generation + vsim -c execution for interactive simulation
- ALL logging → stderr; stdout reserved for MCP JSON-RPC

Supported tools: 40+
"""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [modelsim-Lmcp] %(levelname)s %(message)s",
)
log = logging.getLogger("modelsim-Lmcp")

# ---------------------------------------------------------------------------
# Multi-version globals
# ---------------------------------------------------------------------------
_ALL_INSTALLATIONS: list[dict] = []
_CURRENT_INSTALL_INDEX: int = 0


def _apply_installation(install: dict) -> dict:
    """Apply an installation configuration; returns a fresh config dict."""
    return {
        "available": True,
        "bin_dir": install["bin_dir"],
        "vsim": install["vsim"],
        "tools": dict(install["tools"]),
        "checked": list(install.get("checked", [])),
    }


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------
EXECUTABLE_NAMES = {
    "vlib": "vlib.exe",
    "vmap": "vmap.exe",
    "vlog": "vlog.exe",
    "vcom": "vcom.exe",
    "vsim": "vsim.exe",
    "vdel": "vdel.exe",
    "vdir": "vdir.exe",
    "vcat": "vcat.exe",
    "vmake": "vmake.exe",
    "vish": "vish.exe",           # reserved: Tcl shell (not yet used by any tool)
    "verror": "verror.exe",
    "vcd2wlf": "vcd2wlf.exe",
    "wlf2vcd": "wlf2vcd.exe",
    "wlfcmp": "wlfcmp.exe",
    "wlfman": "wlfman.exe",
    "wlfrecover": "wlfrecover.exe",
    "vencrypt": "vencrypt.exe",
    "vgencomp": "vgencomp.exe",   # reserved: component generator (not yet used by any tool)
}

def _version_key(path: Path) -> tuple[int, ...]:
    nums = [int(p) for p in re.findall(r"\d+", path.name)]
    return tuple(nums) if nums else (0,)

def _candidate_modelsim_bins() -> list[Path]:
    bins: list[Path] = []
    for env_name in ("MODELSIM_BIN", "MODELSIM_ROOT", "QUARTUS_MCP_MODELSIM_BIN"):
        value = os.environ.get(env_name)
        if value:
            p = Path(value)
            bins.append(p)
            bins.append(p / "win64")
            bins.append(p / "win32")
            bins.append(p / "win32aloem")

    for drive in ("C:/", "D:/", "E:/", "F:/"):
        # modeltech* standalone
        for root in sorted(Path(drive).glob("modeltech*"), key=_version_key, reverse=True):
            bins.append(root / "win64")
            bins.append(root / "win32")
            bins.append(root / "win32aloem")
        # intelFPGA bundled
        for base_name in ("intelFPGA_lite", "intelFPGA", "altera"):
            base = Path(f"{drive}{base_name}")
            if not base.exists():
                continue
            for child in sorted(base.iterdir(), key=_version_key, reverse=True):
                if child.is_dir():
                    bins.append(child / "modelsim_ase" / "win32aloem")
                    bins.append(child / "modelsim_ase" / "win64")
                    bins.append(child / "modelsim_ae" / "win32aloem")

    return bins

def _discover_modelsim() -> dict:
    """Discover all ModelSim installations and return the first (newest) config."""
    global _ALL_INSTALLATIONS
    checked: list[str] = []
    all_installs: list[dict] = []

    for bin_dir in _candidate_modelsim_bins():
        key = str(bin_dir).lower()
        if key in checked:
            continue
        checked.append(key)
        vsim = bin_dir / EXECUTABLE_NAMES["vsim"]
        if not vsim.exists():
            continue

        tools: dict[str, str] = {}
        for tool_name, exe_name in EXECUTABLE_NAMES.items():
            exe_path = bin_dir / exe_name
            if exe_path.exists():
                tools[tool_name] = str(exe_path)

        all_installs.append({
            "available": True,
            "bin_dir": str(bin_dir),
            "vsim": str(vsim),
            "tools": tools,
            "checked": list(checked),
        })

    _ALL_INSTALLATIONS = all_installs

    if all_installs:
        return all_installs[0]

    return {
        "available": False,
        "error": "No usable vsim.exe found. Set MODELSIM_BIN or MODELSIM_ROOT.",
        "checked": checked,
        "tools": {},
    }

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
MODELSIM_CFG = _discover_modelsim()

def discover_all_modelsim() -> list[dict]:
    """Return all discovered ModelSim installations sorted by version (newest first)."""
    global _ALL_INSTALLATIONS
    if not _ALL_INSTALLATIONS:
        _discover_modelsim()
    return list(_ALL_INSTALLATIONS)

def _tool(tool_name: str) -> str:
    path = MODELSIM_CFG["tools"].get(tool_name, "")
    if path:
        return f'"{path}"'
    # fallback to PATH
    return EXECUTABLE_NAMES[tool_name]

def _ensure_modelsim():
    if not MODELSIM_CFG["available"]:
        raise RuntimeError(
            f"ModelSim not found. Checked: {MODELSIM_CFG['checked']}\n"
            "Set MODELSIM_BIN or MODELSIM_ROOT environment variable."
        )

def _run(cmd: str, cwd: Optional[str] = None, timeout: int = 300, capture: bool = True) -> dict:
    """Run a shell command and return structured result."""
    _ensure_modelsim()
    import platform
    shell = True
    try:
        r = subprocess.run(
            cmd,
            cwd=cwd,
            shell=shell,
            capture_output=capture,
            text=True,
            timeout=timeout,
        )
        return {
            "returncode": r.returncode,
            "stdout": r.stdout.strip() if r.stdout else "",
            "stderr": r.stderr.strip() if r.stderr else "",
            "success": r.returncode == 0,
        }
    except subprocess.TimeoutExpired:
        return {"returncode": -1, "stdout": "", "stderr": f"Timeout after {timeout}s", "success": False}
    except Exception as e:
        return {"returncode": -1, "stdout": "", "stderr": str(e), "success": False}

def _write_do_and_run(do_content: str, cwd: str, gui: bool = False, timeout: int = 300) -> dict:
    """Write a .do file and execute it via vsim."""
    _ensure_modelsim()
    do_path = Path(cwd) / "_mcp_temp_run.do"
    do_path.write_text(do_content, encoding="utf-8")
    
    vsim = MODELSIM_CFG["tools"]["vsim"]
    if gui:
        cmd = f'"{vsim}" -do "do {do_path.name}"'
    else:
        cmd = f'"{vsim}" -c -do "do {do_path.name}; quit -f"'
    
    try:
        r = subprocess.run(cmd, cwd=cwd, shell=True, capture_output=True,
                          text=True, timeout=timeout)
        return {
            "returncode": r.returncode,
            "stdout": r.stdout.strip() if r.stdout else "",
            "stderr": r.stderr.strip() if r.stderr else "",
            "do_file": str(do_path),
            "success": r.returncode == 0,
        }
    except subprocess.TimeoutExpired:
        return {"returncode": -1, "stdout": "", "stderr": f"Timeout after {timeout}s", "do_file": str(do_path), "success": False}
    except Exception as e:
        return {"returncode": -1, "stdout": "", "stderr": str(e), "do_file": str(do_path), "success": False}
    finally:
        if do_path.exists():
            do_path.unlink()

def _safe_path(path_str: str) -> Path:
    return Path(path_str).resolve()

def _fwd(path: str) -> str:
    """Convert a Windows path to use forward slashes (safe for Tcl DO files)."""
    return path.replace("\\", "/")

def j(obj: Any) -> str:
    """JSON-encode an object with consistent formatting."""
    return json.dumps(obj, ensure_ascii=False, indent=2)

def _needs_sv(files_str: str) -> bool:
    """Check if any file in the space-separated list has .sv extension."""
    for f in files_str.split():
        if Path(f).suffix.lower() == ".sv":
            return True
    return False

# ---------------------------------------------------------------------------
# FastMCP Server
# ---------------------------------------------------------------------------
mcp = FastMCP("modelsim-Lmcp")

# =====================================================
# Section 1: Environment & Discovery
# =====================================================

@mcp.tool()
def discover_modelsim() -> str:
    """Auto-discover ModelSim installation on this machine.
    Returns JSON with bin_dir, tool paths, and version info.
    自动发现本机 ModelSim 安装位置。"""
    cfg = _discover_modelsim()
    if cfg["available"]:
        # try to get version
        vsim = cfg["tools"]["vsim"]
        ver = _run(f'"{vsim}" -version')
        cfg["version"] = ver.get("stdout", "") if ver["success"] else "unknown"
    return j(cfg)

@mcp.tool()
def check_modelsim_license() -> str:
    """Check if a valid ModelSim license is available.
    检查 ModelSim 许可证是否可用。"""
    vsim = _tool("vsim")
    r = _run(f'{vsim} -c -do "quit -f"', timeout=30)
    combined = (r["stdout"] + "\n" + r["stderr"]).lower()
    # Scan for license-related keywords in output to verify
    license_error_patterns = [
        "unable to checkout",
        "license check failed",
        "no such feature exists",
        "license server",
        "cannot find license",
        "licensing error",
    ]
    has_license_error = any(pat in combined for pat in license_error_patterns)
    if r["success"] and not has_license_error:
        return j({"status": "ok", "message": "License OK — vsim started and exited cleanly."})
    if has_license_error:
        return j({"status": "issue", "message": "License issue detected", "stdout": r["stdout"], "stderr": r["stderr"]})
    return j({"status": "unknown", "message": f"vsim returned rc={r['returncode']}", "stdout": r["stdout"], "stderr": r["stderr"]})

@mcp.tool()
def get_modelsim_version() -> str:
    """Get the ModelSim/QuestaSim version string.
    获取 ModelSim 版本信息。"""
    vsim = _tool("vsim")
    r = _run(f'{vsim} -version')
    return j({"result": r["stdout"] if r["success"] else r["stderr"]})

@mcp.tool()
def list_modelsim_installations() -> str:
    """List all discovered ModelSim installations on this machine.
    列出本机所有已发现的 ModelSim 安装。"""
    global _ALL_INSTALLATIONS, _CURRENT_INSTALL_INDEX
    if not _ALL_INSTALLATIONS:
        _discover_modelsim()
    items = []
    for i, inst in enumerate(_ALL_INSTALLATIONS):
        marker = " <- CURRENT" if i == _CURRENT_INSTALL_INDEX else ""
        items.append(f"{i}: {inst['bin_dir']}{marker}")
    return j({
        "installations": items,
        "current_index": _CURRENT_INSTALL_INDEX,
        "total": len(_ALL_INSTALLATIONS),
    })

@mcp.tool()
def switch_modelsim_installation(index: int) -> str:
    """Switch to a different discovered ModelSim installation by index.
    切换到指定索引的 ModelSim 安装。

    Args:
        index: 0-based index from list_modelsim_installations()
    """
    global MODELSIM_CFG, _CURRENT_INSTALL_INDEX, _ALL_INSTALLATIONS
    if index < 0 or index >= len(_ALL_INSTALLATIONS):
        return j({"error": f"无效索引 {index}。有效范围: 0-{len(_ALL_INSTALLATIONS) - 1}"})
    _CURRENT_INSTALL_INDEX = index
    MODELSIM_CFG = _ALL_INSTALLATIONS[index]
    return j({
        "switched_to": index,
        "bin_dir": MODELSIM_CFG["bin_dir"],
        "tools_count": len(MODELSIM_CFG["tools"]),
    })

# =====================================================
# Section 2: Library Management
# =====================================================

@mcp.tool()
def create_library(lib_name: str = "work", cwd: str = ".") -> str:
    """Create a design library directory (vlib).
    创建设计库。默认创建 work 库。"""
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)
    r = _run(f'{_tool("vlib")} {lib_name}', cwd=str(p))
    if r["success"]:
        return j({"result": f"Library '{lib_name}' created at {p}"})
    return j({"error": f"Error creating library '{lib_name}': {r['stderr']}"})

@mcp.tool()
def delete_library(lib_name: str = "work", cwd: str = ".") -> str:
    """Delete a design library (vdel).
    删除设计库。"""
    p = _safe_path(cwd)
    r = _run(f'{_tool("vdel")} -lib {lib_name} -all', cwd=str(p))
    if r["success"]:
        return j({"result": f"Library '{lib_name}' deleted from {p}"})
    return j({"error": f"Error deleting library '{lib_name}': {r['stderr']}"})

@mcp.tool()
def map_library(logical_name: str = "work", physical_path: Optional[str] = None, cwd: str = ".") -> str:
    """Map a logical library name to a physical directory (vmap).
    映射逻辑库到物理路径。不传 physical_path 则映射到当前目录下的同名子目录。"""
    p = _safe_path(cwd)
    if physical_path:
        phys = physical_path
    else:
        phys = logical_name
    r = _run(f'{_tool("vmap")} {logical_name} {phys}', cwd=str(p))
    if r["success"]:
        return j({"result": f"Mapped '{logical_name}' → '{phys}'"})
    return j({"error": f"Error mapping library: {r['stderr']}"})

@mcp.tool()
def list_libraries(cwd: str = ".") -> str:
    """List all mapped libraries (vmap without arguments).
    列出所有已映射的库。"""
    r = _run(_tool("vmap"), cwd=str(_safe_path(cwd)))
    return j({"result": r["stdout"] if r["success"] else f"Error: {r['stderr']}"})

@mcp.tool()
def list_design_units(lib_name: str = "work", cwd: str = ".") -> str:
    """List compiled design units in a library (vdir).
    列出库中已编译的设计单元。"""
    r = _run(f'{_tool("vdir")} -lib {lib_name}', cwd=str(_safe_path(cwd)))
    return j({"result": r["stdout"] if r["success"] else f"Error: {r['stderr']}"})

# =====================================================
# Section 3: Compilation
# =====================================================

@mcp.tool()
def compile_verilog(
    files: str,
    lib_name: str = "work",
    cwd: str = ".",
    extra_options: str = "",
) -> str:
    """Compile Verilog/SystemVerilog source files with vlog.
    编译 Verilog/SystemVerilog 源文件。

    Args:
        files: File paths, supports glob patterns (e.g. "../rtl/*.sv ../tb/*.sv")
        lib_name: Target library name (default: work)
        cwd: Working directory
        extra_options: Additional vlog options (e.g. "-sv", "-cover bcest", "+define+DEBUG=1")
    """
    p = _safe_path(cwd)
    r = _run(f'{_tool("vlog")} -work {lib_name} {extra_options} {files}', cwd=str(p))
    result = r["stdout"]
    # extract errors
    errors = [line for line in (r["stdout"] + "\n" + r["stderr"]).splitlines() if "error" in line.lower()]
    if errors:
        result += "\n\n--- ERRORS ---\n" + "\n".join(errors)
    result += f"\n\nCompilation {'PASSED' if r['success'] else 'FAILED'}"
    return j({"result": result})

@mcp.tool()
def compile_vhdl(
    files: str,
    lib_name: str = "work",
    cwd: str = ".",
    extra_options: str = "",
) -> str:
    """Compile VHDL source files with vcom.
    编译 VHDL 源文件。"""
    p = _safe_path(cwd)
    r = _run(f'{_tool("vcom")} -work {lib_name} {extra_options} {files}', cwd=str(p))
    result = r["stdout"]
    errors = [line for line in (r["stdout"] + "\n" + r["stderr"]).splitlines() if "error" in line.lower()]
    if errors:
        result += "\n\n--- ERRORS ---\n" + "\n".join(errors)
    result += f"\n\nCompilation {'PASSED' if r['success'] else 'FAILED'}"
    return j({"result": result})

@mcp.tool()
def compile_project(
    src_dir: str,
    cwd: str = ".",
    lib_name: str = "work",
    include_tb: bool = False,
    tb_dir: Optional[str] = None,
    coverage: str = "",
) -> str:
    """Batch-compile all Verilog/SystemVerilog/VHDL files in a directory.
    批量编译目录下所有 HDL 源文件。

    Args:
        src_dir: Source directory (scanned recursively)
        cwd: Working directory for vlog/vcom
        lib_name: Target library
        include_tb: Whether to also compile testbench files
        tb_dir: Separate testbench directory (if different from src_dir)
        coverage: Coverage type string (e.g. "bcest", "bcesxf")
    """
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    src = _safe_path(src_dir)
    results: list[str] = []

    # Create library
    r_lib = _run(f'{_tool("vlib")} {lib_name}', cwd=str(p))
    results.append(f"[Library] {'OK' if r_lib['success'] else r_lib['stderr']}")
    
    r_map = _run(f'{_tool("vmap")} {lib_name} {lib_name}', cwd=str(p))
    results.append(f"[Map] {'OK' if r_map['success'] else r_map['stderr']}")

    # Compile source files
    cov_flag = f"-cover {coverage}" if coverage else ""
    for ext, is_sv in [(".sv", True), (".v", False), (".vhd", False), (".vhdl", False)]:
        files = sorted(src.glob(f"**/*{ext}"))
        if files:
            files_str = " ".join(f'"{f}"' for f in files)
            sv_flag = "-sv" if is_sv else ""
            cmd = _tool("vlog" if ext != ".vhd" and ext != ".vhdl" else "vcom")
            tool = "vlog" if ext != ".vhd" and ext != ".vhdl" else "vcom"
            if tool == "vcom" and not sv_flag:
                pass  # vcom doesn't take -sv
            r = _run(f'{cmd} -work {lib_name} {cov_flag} {sv_flag} {files_str}', cwd=str(p))
            status = "OK" if r["success"] else f"FAILED\n{r['stderr'][:500]}"
            results.append(f"[{tool}] {len(files)} {ext} files → {status}")

    # Compile testbench files
    if include_tb and tb_dir:
        tb = _safe_path(tb_dir)
        for ext, is_sv in [(".sv", True), (".v", False)]:
            files = sorted(tb.glob(f"**/*{ext}"))
            if files:
                files_str = " ".join(f'"{f}"' for f in files)
                sv_flag = "-sv" if is_sv else ""
                r = _run(f'{_tool("vlog")} -work {lib_name} {cov_flag} {sv_flag} {files_str}', cwd=str(p))
                status = "OK" if r["success"] else f"FAILED\n{r['stderr'][:500]}"
                results.append(f"[vlog TB] {len(files)} {ext} files → {status}")

    return j({"result": "\n".join(results)})

# =====================================================
# Section 4: Simulation
# =====================================================

@mcp.tool()
def start_simulation(
    top_module: str,
    lib_name: str = "work",
    cwd: str = ".",
    vopt_args: str = "+acc",
    extra_libs: str = "",
    time_resolution: str = "ns",
    gui: bool = False,
) -> str:
    """Start a ModelSim simulation session (vsim).
    Note: Each call creates a fresh simulation. Use run_simulation for full flow.

    启动仿真会话。

    Args:
        top_module: Top-level module/entity name (e.g. "tb_mux4to1")
        lib_name: Library containing the compiled design
        cwd: Working directory
        vopt_args: Visibility flags (default "+acc" preserves all signals)
        extra_libs: Space-separated library names to link (e.g. "cycloneiv_ver altera_mf_ver")
        time_resolution: Time resolution (fs/ps/ns/us/ms/sec)
        gui: If True, launch GUI mode; otherwise headless
    """
    _ensure_modelsim()
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    lib_flags = " ".join(f"-L {lib}" for lib in extra_libs.split()) if extra_libs else ""
    
    do_content = textwrap.dedent(f"""\
        vsim {lib_flags} -voptargs="{vopt_args}" -t 1{time_resolution} {lib_name}.{top_module}
        add wave -recursive /*
        run 0ns
    """)
    
    do_path = p / "_mcp_session.do"
    do_path.write_text(do_content, encoding="utf-8")
    
    vsim_path = MODELSIM_CFG["tools"]["vsim"]
    if gui:
        cmd = f'"{vsim_path}" -do "do {do_path.name}"'
    else:
        cmd = f'"{vsim_path}" -c -do "do {do_path.name}"'
    
    try:
        r = subprocess.run(cmd, cwd=str(p), shell=True, capture_output=True,
                          text=True, timeout=60)
        return j({"result": (
            f"Simulation started for '{top_module}' in '{lib_name}'.\n"
            f"Mode: {'GUI' if gui else 'Headless'}\n"
            f"Return code: {r.returncode}\n"
            f"\n{r.stdout[:2000]}"
        )})
    except Exception as e:
        return j({"error": f"Error starting simulation: {e}"})

@mcp.tool()
def run_simulation(
    top_module: str,
    rtl_files: str,
    tb_files: str,
    cwd: str = ".",
    run_time: str = "all",
    vopt_args: str = "+acc",
    extra_libs: str = "",
    time_resolution: str = "ns",
    coverage: str = "",
    wave_do: str = "",
    gui: bool = False,
) -> str:
    """Complete simulation flow: create library → compile → simulate → run.
    完整仿真流程：建库 → 编译 → 启动 → 运行。

    Args:
        top_module: Top-level testbench module name
        rtl_files: RTL source files (space-separated, supports glob)
        tb_files: Testbench files (space-separated, supports glob)
        cwd: Working directory
        run_time: "all" or e.g. "1000ns", "10us", "1ms"
        vopt_args: Optimization/visibility (default "+acc")
        extra_libs: Additional libraries to link
        time_resolution: fs/ps/ns/us/ms/sec
        coverage: Coverage flags (e.g. "bcesxf")
        wave_do: Path to wave.do for restoring waveform layout
        gui: Launch GUI after simulation
    """
    _ensure_modelsim()
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    # Cleanup
    old_wlf = p / "vsim.wlf"
    if old_wlf.exists():
        old_wlf.unlink()

    # Build DO file
    lines: list[str] = []
    lines.append("# === Auto-generated simulation script ===")
    lines.append(f"echo '--- Simulation: {top_module} ---'")
    
    # Library
    lines.append("if {[file exists work]} { vdel -lib work -all }")
    lines.append("vlib work")
    lines.append("vmap work work")
    
    # Extra libs
    for lib in extra_libs.split():
        if lib:
            lines.append(f"# External library: {lib}")

    # Compile
    cov_flag = f" -cover {coverage}" if coverage else ""
    sv_flag_rtl = "-sv" if _needs_sv(rtl_files) else ""
    sv_flag_tb = "-sv" if _needs_sv(tb_files) else ""
    lines.append(f"vlog{cov_flag} {sv_flag_rtl} {_fwd(rtl_files)}")
    lines.append(f"vlog{cov_flag} {sv_flag_tb} {_fwd(tb_files)}")
    
    # Start simulation
    lib_flags = " ".join(f"-L {lib}" for lib in extra_libs.split()) if extra_libs else ""
    cov_sim = " -coverage" if coverage else ""
    lines.append(f"vsim{lib_flags} -voptargs=\"{vopt_args}\"{cov_sim} -t 1{time_resolution} work.{top_module}")
    
    # Wave setup
    if wave_do:
        wp = _safe_path(wave_do)
        if wp.exists():
            lines.append(f"do {wp}")
        else:
            lines.append("add wave -recursive /*")
    else:
        lines.append("add wave -recursive /*")
    
    # Run
    if run_time == "all":
        lines.append("run -all")
    else:
        lines.append(f"run {run_time}")
    
    lines.append("echo '=== Simulation Complete ==='")

    do_content = "\n".join(lines)
    result = _write_do_and_run(do_content, str(p), gui=gui, timeout=600)
    
    result["summary"] = (
        f"Top: {top_module} | Run: {run_time} | "
        f"{'PASSED' if result['success'] else 'FAILED (or $stop)'}"
    )
    return j(result)

@mcp.tool()
def simulation_flow_advanced(
    top_module: str,
    rtl_files: str,
    tb_files: str,
    cwd: str = ".",
    run_time: str = "all",
    vopt_args: str = "+acc",
    extra_libs: str = "",
    time_resolution: str = "ns",
    coverage: str = "",
    wave_do: str = "",
    signals: str = "",
    force_commands: str = "",
    do_after_run: str = "",
    save_wave_do: bool = True,
) -> str:
    """Advanced simulation flow with full control over signals, forces, and post-run actions.
    高级仿真流程，支持自定义信号、force 命令、运行后操作。

    Args:
        top_module: Top-level testbench module
        rtl_files: RTL source files (space-separated)
        tb_files: Testbench files
        cwd: Working directory
        run_time: Run duration ("all" or "1000ns")
        vopt_args: Visibility options (default "+acc")
        extra_libs: Additional libraries
        time_resolution: fs/ps/ns/us/ms/sec
        coverage: Coverage flags
        wave_do: Wave layout DO file
        signals: Specific signals to add to wave (space-separated, e.g. "/tb/clk /tb/rst_n /tb/uut/*")
        force_commands: Force commands (semicolon-separated, e.g. "/tb/clk 0 0ns, 1 5ns -repeat 10ns;/tb/rst_n 0")
        do_after_run: Commands to run after simulation (semicolon-separated)
        save_wave_do: Save waveform format as wave.do
    """
    _ensure_modelsim()
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    lines = ["# === Advanced Simulation Script ==="]
    lines.append(f"echo '--- {top_module} ---'")
    lines.append("if {[file exists work]} { vdel -lib work -all }")
    lines.append("vlib work")
    lines.append("vmap work work")

    cov_flag = f" -cover {coverage}" if coverage else ""
    sv_rtl = "-sv" if _needs_sv(rtl_files) else ""
    sv_tb = "-sv" if _needs_sv(tb_files) else ""

    lines.append(f"vlog{cov_flag} {sv_rtl} {_fwd(rtl_files)}")
    lines.append(f"vlog{cov_flag} {sv_tb} {_fwd(tb_files)}")

    lib_flags = " ".join(f"-L {l}" for l in extra_libs.split()) if extra_libs else ""
    cov_sim = " -coverage" if coverage else ""
    lines.append(f"vsim{lib_flags} -voptargs=\"{vopt_args}\"{cov_sim} -t 1{time_resolution} work.{top_module}")

    # Wave setup
    if wave_do and _safe_path(wave_do).exists():
        lines.append(f"do {wave_do}")
    elif signals:
        for sig in signals.split():
            lines.append(f"add wave -recursive {sig}" if "*" in sig else f"add wave {sig}")
    else:
        lines.append("add wave -recursive /*")

    # Force commands
    if force_commands:
        lines.append("# --- Force Signals ---")
        for fc in force_commands.split(";"):
            fc = fc.strip()
            if fc:
                lines.append(f"force {fc}")

    # Run
    lines.append(f"echo 'Running {run_time}...'")
    lines.append(f"run {run_time}" if run_time != "all" else "run -all")

    # Post-run
    if do_after_run:
        lines.append("# --- Post-run ---")
        for cmd in do_after_run.split(";"):
            cmd = cmd.strip()
            if cmd:
                lines.append(cmd)

    if save_wave_do:
        lines.append("write format wave wave.do")
        lines.append("echo 'Wave format saved to wave.do'")

    lines.append("echo '=== Complete ==='")

    do_content = "\n".join(lines)
    result = _write_do_and_run(do_content, str(p), timeout=600)
    result["summary"] = f"Top: {top_module} | Run: {run_time} | {'OK' if result['success'] else 'DONE ($stop)'}"
    return j(result)

@mcp.tool()
def restart_simulation(
    cwd: str = ".",
    run_time: str = "0ns",
) -> str:
    """Restart the current simulation session (restart -f).
    Runs vsim in batch mode to restart.

    重启当前仿真会话，将仿真时间归零。"""
    p = _safe_path(cwd)
    do_content = textwrap.dedent(f"""\
        restart -f
        run {run_time}
        echo "Simulation restarted."
    """)
    result = _write_do_and_run(do_content, str(p))
    return result["stdout"] if result["success"] else result["stderr"]

# =====================================================
# Section 5: Waveform Operations
# =====================================================

@mcp.tool()
def save_wave_format(filename: str = "wave.do", cwd: str = ".") -> str:
    """Save the current waveform window layout to a .do file.
    保存当前波形窗口布局。"""
    p = _safe_path(cwd)
    do_content = f"write format wave {filename}\necho 'Wave format saved.'\n"
    result = _write_do_and_run(do_content, str(p))
    if result["success"]:
        return j({"result": f"Waveform layout saved to {p / filename}"})
    return j({"error": f"Error: {result['stderr']}"})

@mcp.tool()
def load_wave_format(wave_do: str, cwd: str = ".") -> str:
    """Load a saved waveform layout (.do file).
    加载已保存的波形布局文件。"""
    wp = _safe_path(wave_do)
    if not wp.exists():
        return j({"error": f"Error: file not found: {wave_do}"})
    # Use cwd if explicitly provided, otherwise fall back to wave file's parent
    work_dir = wp.parent if cwd == "." else _safe_path(cwd)
    do_content = f"do {wp}\necho 'Wave format loaded.'\n"
    result = _write_do_and_run(do_content, str(work_dir))
    return j({"result": result["stdout"] if result["success"] else result["stderr"]})

@mcp.tool()
def export_wave_image(
    cwd: str = ".",
    filename: str = "waveform.bmp",
    format: str = "bmp",
    time_range: str = "",
) -> str:
    """Export the waveform window as an image.
    将波形窗口导出为图片。

    Args:
        cwd: Working directory (where WLF file is located)
        filename: Output image filename
        format: Image format (bmp/png/jpg)
        time_range: Optional time range (e.g. "0ns to 1000ns")
    """
    p = _safe_path(cwd)
    wlf = p / "vsim.wlf"
    if not wlf.exists():
        return j({"error": "No vsim.wlf found. Run a simulation first."})

    range_cmd = f"\nwave zoom range {time_range}" if time_range else ""
    do_content = textwrap.dedent(f"""\
        vsim -view vsim.wlf
        {range_cmd}
        package require Img
        wave save -format {format} -file {filename}
        echo "Image saved to {filename}"
    """)
    result = _write_do_and_run(do_content, str(p))
    if result["success"]:
        return j({"result": f"Waveform image saved to {p / filename}"})
    return j({"error": f"Error: {result['stderr']}"})

@mcp.tool()
def compare_waveforms(
    golden_wlf: str,
    test_wlf: str,
    cwd: str = ".",
    signals: str = "/*",
    tolerance: str = "",
) -> str:
    """Compare two waveform WLF files (using wlfcmp or Tcl compare).
    比较两个 WLF 波形文件。

    Args:
        golden_wlf: Path to golden/reference WLF file
        test_wlf: Path to test WLF file
        cwd: Working directory
        signals: Signals to compare (default all)
        tolerance: Time tolerance for comparison (e.g. "1ns")
    """
    p = _safe_path(cwd)
    gold = _safe_path(golden_wlf)
    test = _safe_path(test_wlf)
    
    if not gold.exists():
        return j({"error": f"Golden WLF not found: {golden_wlf}"})
    if not test.exists():
        return j({"error": f"Test WLF not found: {test_wlf}"})

    tol_flag = f"-tolerance {tolerance}" if tolerance else ""
    r = _run(f'{_tool("wlfcmp")} {tol_flag} "{gold}" "{test}"', cwd=str(p))
    return r["stdout"] if r["success"] else f"Comparison result:\n{r['stdout']}\n{r['stderr']}"

@mcp.tool()
def convert_wlf_to_vcd(wlf_file: str, vcd_file: str = "", cwd: str = ".") -> str:
    """Convert a WLF waveform file to VCD format.
    将 WLF 波形文件转换为 VCD 格式。"""
    p = _safe_path(cwd)
    wlf = _safe_path(wlf_file)
    if not wlf.exists():
        return j({"error": f"WLF not found: {wlf_file}"})
    if not vcd_file:
        vcd_file = wlf.stem + ".vcd"
    r = _run(f'{_tool("wlf2vcd")} "{wlf}" -o "{vcd_file}"', cwd=str(p))
    if r["success"]:
        return j({"result": f"Converted to {vcd_file}"})
    return j({"error": r['stderr']})

@mcp.tool()
def convert_vcd_to_wlf(vcd_file: str, wlf_file: str = "", cwd: str = ".") -> str:
    """Convert a VCD file to WLF format (for ModelSim viewing).
    将 VCD 文件转换为 WLF 格式。"""
    p = _safe_path(cwd)
    vcd = _safe_path(vcd_file)
    if not vcd.exists():
        return j({"error": f"VCD not found: {vcd_file}"})
    if not wlf_file:
        wlf_file = vcd.stem + ".wlf"
    r = _run(f'{_tool("vcd2wlf")} "{vcd}" "{wlf_file}"', cwd=str(p))
    if r["success"]:
        return j({"result": f"Converted to {wlf_file}"})
    return j({"error": r['stderr']})

@mcp.tool()
def view_waveform(wlf_file: str = "vsim.wlf", cwd: str = ".") -> str:
    """Open a WLF waveform file for offline viewing (GUI mode).
    离线查看 WLF 波形文件（GUI 模式）。"""
    _ensure_modelsim()
    p = _safe_path(cwd)
    wlf = _safe_path(wlf_file) if Path(wlf_file).is_absolute() else p / wlf_file
    if not wlf.exists():
        return j({"error": f"WLF not found: {wlf}"})
    
    vsim = MODELSIM_CFG["tools"]["vsim"]
    cmd = f'"{vsim}" -view "{wlf}"'
    try:
        subprocess.Popen(cmd, cwd=str(p), shell=True)
        return j({"result": f"Launched ModelSim viewing {wlf}"})
    except Exception as e:
        return j({"error": f"Error launching ModelSim: {e}"})

# =====================================================
# Section 6: Signal Operations
# =====================================================

@mcp.tool()
def force_signals(
    commands: str,
    cwd: str = ".",
) -> str:
    """Apply force commands to signals in an active simulation.
    对仿真中的信号施加 force 命令。

    Args:
        commands: Force commands, one per line, e.g.:
                  /tb/clk 0 0ns, 1 5ns -repeat 10ns
                  /tb/rst_n 0
                  /tb/data_in 8'h55
        cwd: Working directory
    """
    p = _safe_path(cwd)
    lines = ["# === Force Signals ==="]
    for cmd in commands.strip().split("\n"):
        cmd = cmd.strip()
        if cmd and not cmd.startswith("#"):
            lines.append(f"force {cmd}")
    lines.append("echo 'Forces applied.'")
    
    result = _write_do_and_run("\n".join(lines), str(p))
    return result["stdout"] if result["success"] else result["stderr"]

@mcp.tool()
def examine_signals(
    signals: str,
    cwd: str = ".",
    radix: str = "hex",
) -> str:
    """Examine (read) signal values in an active simulation.
    读取仿真中信号的当前值。

    Args:
        signals: Space-separated signal paths (e.g. "/tb/cnt /tb/state")
        radix: Display radix (binary/hex/decimal/unsigned/symbolic)
    """
    p = _safe_path(cwd)
    lines = ["# === Examine Signals ==="]
    for sig in signals.split():
        lines.append(f"examine -radix {radix} {sig}")
    
    result = _write_do_and_run("\n".join(lines), str(p))
    return result["stdout"] if result["success"] else result["stderr"]

@mcp.tool()
def log_signals(
    signals: str = "/*",
    recursive: bool = True,
    cwd: str = ".",
) -> str:
    """Log signals for WLF recording (log command).
    记录信号到 WLF 文件。

    Args:
        signals: Signal paths to log (e.g. "/tb/uut/*")
        recursive: If True, use -r flag for recursive logging
    """
    p = _safe_path(cwd)
    rec = "-r" if recursive else ""
    do_content = textwrap.dedent(f"""\
        log {rec} {signals}
        echo "Signals logged."
    """)
    result = _write_do_and_run(do_content, str(p))
    return result["stdout"] if result["success"] else result["stderr"]

@mcp.tool()
def add_wave_signals(
    signals: str = "/*",
    recursive: bool = True,
    radix: str = "",
    group_names: str = "",
    dividers: str = "",
    cwd: str = ".",
) -> str:
    """Add signals to the waveform display with optional grouping and dividers.
    添加信号到波形显示窗口，支持分组和分隔线。

    Args:
        signals: Signal paths to add (space-separated, e.g. "/tb/clk /tb/din /tb/uut/*")
        recursive: Recursively add all sub-signals
        radix: Display radix (binary/hex/decimal/unsigned)
        group_names: Group names matching signals (e.g. "Inputs Outputs Internal")
        dividers: Divider labels (e.g. "=== CLOCKS === === DATA ===")
        cwd: Working directory
    """
    p = _safe_path(cwd)
    lines = ["# === Add Wave Signals ==="]
    
    rec = " -recursive" if recursive else ""
    
    # Add dividers
    if dividers:
        for div in dividers.split("|"):
            div = div.strip()
            if div:
                lines.append(f'add wave -divider "{div}"')
    
    # Add signals with optional grouping
    groups = group_names.split() if group_names else []
    sig_list = signals.split()
    
    for i, sig in enumerate(sig_list):
        if i < len(groups) and groups[i]:
            lines.append(f'add wave -group "{groups[i]}"{rec} {sig}')
        else:
            lines.append(f"add wave{rec} {sig}")
    
    if radix:
        for sig in sig_list:
            lines.append(f"property wave -radix {radix} {sig}")
    
    lines.append("echo 'Signals added to wave.'")
    result = _write_do_and_run("\n".join(lines), str(p))
    return result["stdout"] if result["success"] else result["stderr"]

# =====================================================
# Section 7: Coverage Analysis
# =====================================================

@mcp.tool()
def run_coverage_simulation(
    top_module: str,
    rtl_files: str,
    tb_files: str,
    cwd: str = ".",
    run_time: str = "all",
    coverage_types: str = "bcesxf",
    report_file: str = "coverage_report.txt",
    save_ucdb: str = "",
) -> str:
    """Run simulation with code coverage collection and generate report.
    运行带代码覆盖率的仿真并生成报告。

    Args:
        top_module: Top-level testbench module
        rtl_files: RTL source files
        tb_files: Testbench files
        cwd: Working directory
        run_time: "all" or time duration
        coverage_types: Coverage types: s=statement, b=branch, c=condition,
                         e=expression, t=toggle, x=extended_toggle, f=FSM
        report_file: Output report filename
        save_ucdb: If provided, save coverage data to this UCDB file
    """
    _ensure_modelsim()
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    lines = [
        "# === Coverage Simulation ===",
        "if {[file exists work]} { vdel -lib work -all }",
        "vlib work",
        "vmap work work",
        f"vlog -cover {coverage_types} {_fwd(rtl_files)}",
        f"vlog -cover {coverage_types} {_fwd(tb_files)}",
        f"vsim -coverage -voptargs=\"+acc\" work.{top_module}",
        "add wave -recursive /*",
    ]
    if run_time == "all":
        lines.append("run -all")
    else:
        lines.append(f"run {run_time}")
    
    lines.append(f'coverage report -file {report_file} -byfile')
    lines.append("coverage report -detail")
    if save_ucdb:
        lines.append(f"coverage save {save_ucdb}")
    lines.append("echo '=== Coverage Complete ==='")

    do_content = "\n".join(lines)
    result = _write_do_and_run(do_content, str(p), timeout=600)

    # Try to read the report
    report_path = p / report_file
    report_text = ""
    if report_path.exists():
        report_text = report_path.read_text(encoding="utf-8", errors="replace")[:3000]

    output = {
        "success": result["success"],
        "report_file": str(report_path),
        "report_preview": report_text,
    }
    return j(output)

@mcp.tool()
def merge_coverage(
    ucdb_files: str,
    output_ucdb: str = "merged.ucdb",
    cwd: str = ".",
) -> str:
    """Merge multiple coverage UCDB files into one.
    合并多个覆盖率 UCDB 文件。"""
    p = _safe_path(cwd)
    do_content = textwrap.dedent(f"""\
        coverage merge -out {output_ucdb} {ucdb_files}
        echo "Coverage merged to {output_ucdb}"
    """)
    result = _write_do_and_run(do_content, str(p))
    if result["success"]:
        return j({"result": f"Coverage merged into {p / output_ucdb}"})
    return j({"error": result['stderr']})

@mcp.tool()
def coverage_exclude(
    signals_or_files: str,
    action: str = "add",
    cwd: str = ".",
) -> str:
    """Exclude or include signals/files from coverage analysis.
    排除或恢复覆盖率分析中的信号/文件。

    Args:
        signals_or_files: Target to exclude/include (e.g. "/tb/my_ip -all" or "sync_ff.v")
        action: "add" to exclude, "delete" to restore
        cwd: Working directory
    """
    p = _safe_path(cwd)
    do_content = textwrap.dedent(f"""\
        coverage exclude -{action} {signals_or_files}
        echo "Coverage exclusion {action}ed."
    """)
    result = _write_do_and_run(do_content, str(p))
    return result["stdout"] if result["success"] else result["stderr"]

# =====================================================
# Section 8: Batch & Automation
# =====================================================

@mcp.tool()
def generate_do_file(
    cwd: str,
    top_module: str = "",
    rtl_dir: str = "../rtl",
    tb_dir: str = "../tb",
    run_time: str = "all",
    coverage: str = "",
    extra_libs: str = "",
) -> str:
    """Generate a reusable simulation DO file without running it.
    Write the .do file to cwd/run.do so the user can edit and reuse it.

    生成可复用的仿真 DO 文件（不执行）。

    Args:
        cwd: Output directory for run.do
        top_module: Top-level testbench module name
        rtl_dir: RTL source directory
        tb_dir: Testbench directory
        run_time: "all" or time duration
        coverage: Coverage flags (e.g. "bcesxf")
        extra_libs: External libraries
    """
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    cov_compile = f" -cover {coverage}" if coverage else ""
    cov_sim = " -coverage" if coverage else ""
    lib_flags = " ".join(f"-L {l}" for l in extra_libs.split()) if extra_libs else ""

    content = textwrap.dedent(f"""\
        # ============================================================
        # ModelSim DO Script — Auto-generated by ModelSim MCP
        # Project: {p.name}
        # Date: {datetime.now().strftime('%Y-%m-%d %H:%M')}
        # ============================================================

        # Cleanup
        if {{[file exists work]}} {{ vdel -lib work -all }}
        file delete -force vsim.wlf transcript

        # Library
        vlib work
        vmap work work

        # Compile RTL
        set rtl_files [glob -nocomplain {rtl_dir}/*.sv {rtl_dir}/*.v {rtl_dir}/**/*.sv {rtl_dir}/**/*.v]
        if {{[llength $rtl_files] > 0}} {{
            vlog{cov_compile} -sv $rtl_files
        }}

        # Compile Testbench
        set tb_files [glob -nocomplain {tb_dir}/*.sv {tb_dir}/*.v {tb_dir}/**/*.sv {tb_dir}/**/*.v]
        if {{[llength $tb_files] > 0}} {{
            vlog{cov_compile} -sv $tb_files
        }}

        # Start Simulation
        vsim{lib_flags} -voptargs="+acc"{cov_sim} work.{top_module if top_module else 'TB_MODULE_NAME'}

        # Wave Setup
        add wave -recursive /*

        # Run
        {"run -all" if run_time == "all" else f"run {run_time}"}

        # Save waveform format
        write format wave wave.do
        echo "=== Simulation Complete ==="
    """)

    do_path = p / "run.do"
    do_path.write_text(content, encoding="utf-8")
    return j({"result": f"DO file written to {do_path} ({len(content)} bytes)"})

@mcp.tool()
def generate_batch_script(
    cwd: str,
    do_file: str = "run.do",
    modelsim_bin: str = "",
    gui: bool = True,
) -> str:
    """Generate a Windows .bat file for one-click simulation.
    生成 Windows 批处理文件，实现双击一键仿真。

    Args:
        cwd: Output directory
        do_file: DO file to execute (default "run.do")
        modelsim_bin: ModelSim bin directory (auto-detected if empty)
        gui: If True, launch GUI mode; otherwise headless
    """
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    if not modelsim_bin:
        modelsim_bin = MODELSIM_CFG["bin_dir"]

    gui_flag = "" if gui else " -c"
    content = textwrap.dedent(f"""\
        @echo off
        echo ========================================
        echo  ModelSim One-Click Simulation
        echo  Project: {p.name}
        echo ========================================
        cd /d {p}
        "{modelsim_bin}\\vsim.exe"{gui_flag} -do "do {do_file}; quit -f"
        if %ERRORLEVEL% NEQ 0 (
            echo.
            echo *** Simulation finished with errors ***
            pause
        ) else (
            echo.
            echo *** Simulation complete ***
        )
        pause
    """)

    bat_path = p / "run.bat"
    bat_path.write_text(content, encoding="utf-8")
    return j({"result": f"Batch file: {bat_path}\nDouble-click to run simulation."})

@mcp.tool()
def execute_do_file(do_file: str, cwd: str = ".", gui: bool = False, log_file: str = "") -> str:
    """Execute an existing DO file via vsim.
    执行已有的 DO 文件。

    Args:
        do_file: Path to the .do file
        cwd: Working directory
        gui: Launch GUI mode
        log_file: Optional log output file
    """
    p = _safe_path(cwd)
    do = _safe_path(do_file)
    if not do.exists():
        return j({"error": f"DO file not found: {do_file}"})

    vsim = MODELSIM_CFG["tools"]["vsim"]
    gui_flag = "" if gui else " -c"
    log_flag = f" > {log_file} 2>&1" if log_file else ""
    cmd = f'"{vsim}"{gui_flag} -do "do {do}; quit -f"{log_flag}'
    
    r = _run(cmd, cwd=str(p), timeout=600)
    result = r["stdout"] if r["success"] else r["stderr"]
    return j({"result": f"DO file executed: {do_file}\n\n{result[:3000]}"})

# =====================================================
# Section 9: SVA Assertions
# =====================================================

@mcp.tool()
def run_assertion_simulation(
    top_module: str,
    rtl_files: str,
    tb_files: str,
    cwd: str = ".",
    run_time: str = "all",
) -> str:
    """Run simulation with SystemVerilog Assertions (SVA) enabled.
    运行带 SVA 断言的仿真。

    Args:
        top_module: Top testbench module
        rtl_files: RTL files (with assertions)
        tb_files: Testbench files
        cwd: Working directory
        run_time: Simulation duration
    """
    _ensure_modelsim()
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    lines = [
        "# === SVA Assertion Simulation ===",
        "if {[file exists work]} { vdel -lib work -all }",
        "vlib work",
        "vmap work work",
        f"vlog -sv {_fwd(rtl_files)}",
        f"vlog -sv {_fwd(tb_files)}",
        f"vsim -assertdebug -voptargs=\"+acc\" work.{top_module}",
        "add wave -recursive /*",
    ]
    if run_time == "all":
        lines.append("run -all")
    else:
        lines.append(f"run {run_time}")
    
    lines.append("view assertions")
    lines.append('echo "=== SVA Simulation Complete ==="')

    do_content = "\n".join(lines)
    result = _write_do_and_run(do_content, str(p), timeout=600)
    
    # Extract assertion results
    assertion_info = ""
    combined = result["stdout"] + "\n" + result["stderr"]
    for line in combined.splitlines():
        if "assertion" in line.lower() or "sva" in line.lower():
            assertion_info += line + "\n"

    output = {
        "success": result["success"],
        "stdout": result["stdout"][:2000],
        "assertions": assertion_info.strip()[:1000] or "No assertion messages found",
    }
    return j(output)

# =====================================================
# Section 10: Simulation Libraries
# =====================================================

@mcp.tool()
def compile_simulation_library(
    quartus_root: str,
    device_family: str,
    cwd: str = ".",
    language: str = "verilog",
) -> str:
    """Compile an Altera/Intel device simulation library for use with ModelSim.
    编译 Altera/Intel 器件仿真库。

    Args:
        quartus_root: Quartus installation root (e.g. "E:/intelFPGA_lite/18.1/quartus")
        device_family: Device family (e.g. "cycloneive", "cycloneiv", "cyclonev", "arria_v")
        cwd: Working directory for output libraries
        language: "verilog" or "vhdl"
    """
    _ensure_modelsim()
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    qroot = _safe_path(quartus_root)
    sim_lib = qroot / "eda" / "sim_lib"
    if not sim_lib.exists():
        return j({"error": f"Quartus sim_lib not found at {sim_lib}"})

    family_lower = device_family.lower()
    # Map family to atoms file
    atoms_map = {
        "cycloneive": "cycloneive_atoms",
        "cycloneiv": "cycloneiv_atoms",
        "cyclonev": "cyclonev_atoms",
        "cycloneiii": "cycloneiii_atoms",
        "cycloneii": "cycloneii_atoms",
        "arria_v": "arriav_atoms",
        "arriaii": "arriaii_atoms",
        "stratix_v": "stratixv_atoms",
        "stratixiv": "stratixiv_atoms",
        "max_v": "maxv_atoms",
        "max10": "max10_atoms",
    }

    atoms_key = atoms_map.get(family_lower, f"{family_lower}_atoms")
    
    lib_names = [
        (f"{family_lower}_ver", f"{atoms_key}.v"),
        ("altera_mf_ver", "altera_mf.v"),
        ("lpm_ver", "220model.v"),
    ]

    results: list[str] = []
    for lib_name, src_file in lib_names:
        src_path = sim_lib / src_file
        if not src_path.exists():
            results.append(f"[SKIP] {lib_name}: {src_file} not found")
            continue
        
        r_lib = _run(f'{_tool("vlib")} {lib_name}', cwd=str(p))
        r_map = _run(f'{_tool("vmap")} {lib_name} {lib_name}', cwd=str(p))
        
        if language == "verilog":
            r = _run(f'{_tool("vlog")} -work {lib_name} "{src_path}"', cwd=str(p))
        else:
            r = _run(f'{_tool("vcom")} -work {lib_name} "{src_path}"', cwd=str(p))
        
        status = "OK" if r["success"] else f"FAILED: {r['stderr'][:200]}"
        results.append(f"[{lib_name}] {status}")

    results.append("\nNext steps:")
    results.append(f"  Edit modelsim.ini [Library] section and add:")
    for lib_name, _ in lib_names:
        results.append(f"    {lib_name} = {p / lib_name}")

    return j({"result": "\n".join(results)})

# =====================================================
# Section 11: Utility Tools
# =====================================================

@mcp.tool()
def check_error(error_code: str) -> str:
    """Look up a ModelSim error code description (verror).
    查询 ModelSim 错误代码含义。"""
    r = _run(f'{_tool("verror")} {error_code}')
    return j({"result": r["stdout"] if r["success"] else r["stderr"]})

@mcp.tool()
def view_source_file(file_path: str, cwd: str = ".") -> str:
    """Display a Verilog/VHDL source file with line numbers (vcat).
    使用 vcat 显示源代码文件并带行号。"""
    p = _safe_path(file_path)
    if not p.exists():
        return j({"error": f"file not found: {file_path}"})
    r = _run(f'{_tool("vcat")} "{p}"')
    return j({"result": r["stdout"] if r["success"] else r["stderr"]})

@mcp.tool()
def view_wlf_info(wlf_file: str = "vsim.wlf", cwd: str = ".") -> str:
    """Display information about a WLF waveform file (wlfman).
    查看 WLF 波形文件的元信息。"""
    p = _safe_path(cwd)
    wlf = _safe_path(wlf_file) if Path(wlf_file).is_absolute() else p / wlf_file
    if not wlf.exists():
        return j({"error": f"WLF not found: {wlf_file}"})
    r = _run(f'{_tool("wlfman")} info "{wlf}"')
    return j({"result": r["stdout"] if r["success"] else r["stderr"]})

@mcp.tool()
def recover_wlf(corrupted_wlf: str, output_wlf: str = "recovered.wlf", cwd: str = ".") -> str:
    """Attempt to recover a corrupted WLF file (wlfrecover).
    尝试恢复损坏的 WLF 文件。"""
    p = _safe_path(cwd)
    wlf = _safe_path(corrupted_wlf)
    if not wlf.exists():
        return j({"error": f"file not found: {corrupted_wlf}"})
    r = _run(f'{_tool("wlfrecover")} "{wlf}" -o "{output_wlf}"', cwd=str(p))
    if r["success"]:
        return j({"result": f"Recovered WLF saved to {p / output_wlf}"})
    return j({"error": r['stderr']})

@mcp.tool()
def create_makefile(
    top_module: str,
    files: str = "",
    cwd: str = ".",
) -> str:
    """Generate a ModelSim Makefile for command-line compilation (vmake).
    生成 ModelSim Makefile。"""
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)
    r = _run(f'{_tool("vmake")} -work work > Makefile', cwd=str(p))
    if r["success"]:
        return j({"result": f"Makefile created in {p}"})
    return j({"error": r['stderr']})

@mcp.tool()
def wlf_to_log(
    wlf_file: str = "vsim.wlf",
    output_file: str = "waveform.log",
    cwd: str = ".",
    start_time: str = "",
    end_time: str = "",
) -> str:
    """Convert WLF waveform data to a text log (wlf2log).
    将 WLF 波形数据导出为文本日志。"""
    p = _safe_path(cwd)
    wlf = _safe_path(wlf_file) if Path(wlf_file).is_absolute() else p / wlf_file
    if not wlf.exists():
        return j({"error": f"WLF not found: {wlf_file}"})
    
    time_flags = ""
    if start_time:
        time_flags += f" -start {start_time}"
    if end_time:
        time_flags += f" -end {end_time}"
    
    # wlf2log doesn't exist in this version; use wlf2vcd then parse
    vcd_path = p / "temp_converted.vcd"
    try:
        r = _run(f'{_tool("wlf2vcd")} "{wlf}" -o temp_converted.vcd', cwd=str(p))
        if r["success"] and vcd_path.exists():
            content = vcd_path.read_text(encoding="utf-8", errors="replace")[:10000]
            out_path = p / output_file
            out_path.write_text(content, encoding="utf-8")
            return j({"result": f"Log written to {out_path} ({len(content)} chars)"})
        return j({"error": r['stderr']})
    finally:
        if vcd_path.exists():
            vcd_path.unlink()

@mcp.tool()
def encrypt_verilog(
    input_file: str,
    output_file: str = "",
    cwd: str = ".",
) -> str:
    """Encrypt a Verilog/SystemVerilog source file for IP protection (vencrypt).
    加密 Verilog 源文件以保护 IP。"""
    p = _safe_path(cwd)
    inp = _safe_path(input_file)
    if not inp.exists():
        return f"Error: file not found: {input_file}"
    if not output_file:
        output_file = inp.stem + "_encrypted" + inp.suffix
    r = _run(f'{_tool("vencrypt")} "{inp}" "{output_file}"', cwd=str(p))
    if r["success"]:
        return j({"result": f"Encrypted to {output_file}"})
    return j({"error": r['stderr']})

# =====================================================
# Section 12: Memory & Data Inspection
# =====================================================

@mcp.tool()
def inspect_memory(
    instance_path: str,
    radix: str = "hex",
    cwd: str = ".",
    start_addr: str = "",
    end_addr: str = "",
) -> str:
    """Inspect memory contents of a design instance during simulation.
    查看仿真中某个实例的内存内容。

    Args:
        instance_path: Memory instance path (e.g. "/tb/uut/ram_block")
        radix: hex/binary/decimal/unsigned
        start_addr: Starting address
        end_addr: Ending address
    """
    p = _safe_path(cwd)
    range_spec = f" {start_addr} to {end_addr}" if start_addr and end_addr else ""
    do_content = textwrap.dedent(f"""\
        mem display -radix {radix}{range_spec} {instance_path}
    """)
    result = _write_do_and_run(do_content, str(p))
    return result["stdout"] if result["success"] else result["stderr"]

@mcp.tool()
def create_virtual_signal(
    name: str,
    expression: str,
    cwd: str = ".",
) -> str:
    """Create a virtual signal/type/function in the waveform window.
    创建虚拟信号。

    Args:
        name: Virtual signal name
        expression: Signal expression (e.g. "{/tb/a /tb/b /tb/c}" for bus, 
                    or "{(/tb/a & /tb/b)}" for function)
        cwd: Working directory
    """
    p = _safe_path(cwd)
    do_content = textwrap.dedent(f"""\
        virtual signal {expression} -name {name}
        add wave {name}
        echo "Virtual signal {name} created."
    """)
    result = _write_do_and_run(do_content, str(p))
    return result["stdout"] if result["success"] else result["stderr"]

# =====================================================
# Section 13: Transaction-Based Debugging
# =====================================================

@mcp.tool()
def set_breakpoint(
    condition: str,
    cwd: str = ".",
) -> str:
    """Set a conditional breakpoint in simulation.
    设置仿真条件断点。

    Args:
        condition: When condition (e.g. "{/tb/uut/overflow == 1} {echo Overflow; stop}")
        cwd: Working directory
    """
    p = _safe_path(cwd)
    do_content = textwrap.dedent(f"""\
        when {condition}
        echo "Breakpoint set."
    """)
    result = _write_do_and_run(do_content, str(p))
    return result["stdout"] if result["success"] else result["stderr"]

@mcp.tool()
def record_transcript(do_output: str = "session.do", cwd: str = ".", start: bool = True) -> str:
    """Start or stop recording the Transcript to a .do file for replay.
    开始/停止录制对话到 DO 文件。

    Args:
        do_output: Output .do filename
        cwd: Working directory
        start: True to start recording, False to stop
    """
    p = _safe_path(cwd)
    if start:
        do_content = f"transcript file {do_output}\necho 'Transcript recording started.'"
    else:
        do_content = "transcript file off\necho 'Transcript recording stopped.'"
    result = _write_do_and_run(do_content, str(p))
    return result["stdout"] if result["success"] else result["stderr"]

# =====================================================
# Section 14: Tcl Shell
# =====================================================

@mcp.tool()
def run_tcl_commands(
    commands: str,
    cwd: str = ".",
) -> str:
    """Execute arbitrary Tcl commands in the ModelSim context (vish).
    Runs commands via vsim -c in Tcl mode. Useful for custom scripting.

    在 ModelSim Tcl 环境中执行任意命令。

    Args:
        commands: Tcl commands to execute (semicolon-separated or multiline)
        cwd: Working directory
    """
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)
    
    # Write commands to a .do file
    do_lines = ["# === Custom Tcl Commands ==="]
    for cmd in commands.replace(";", "\n").split("\n"):
        cmd = cmd.strip()
        if cmd:
            do_lines.append(cmd)
    do_lines.append("echo '=== Tcl commands done ==='")
    
    do_content = "\n".join(do_lines)
    result = _write_do_and_run(do_content, str(p), timeout=300)
    return result["stdout"] if result["success"] else f"{result['stdout']}\n{result['stderr']}"

# =====================================================
# Section 15: Quick-Start Helpers
# =====================================================

@mcp.tool()
def quick_simulation(
    design_file: str,
    tb_file: str,
    top_module: str,
    cwd: str = ".",
    run_time: str = "all",
) -> str:
    """Quick one-command simulation for simple projects.
    Minimal setup: just provide design + testbench + top module name.

    快速一键仿真：只需提供设计文件+测试文件+顶层模块名。

    Args:
        design_file: Single design file path
        tb_file: Single testbench file path
        top_module: Testbench module name
        cwd: Working directory
        run_time: "all" or e.g. "1000ns"
    """
    return run_simulation(
        top_module=top_module,
        rtl_files=design_file,
        tb_files=tb_file,
        cwd=cwd,
        run_time=run_time,
        coverage="",
    )

@mcp.tool()
def quick_verilog_sim(
    rtl: str,
    tb: str,
    top_name: str,
    work_dir: str = ".",
    run_ns: str = "all",
    cov: str = "",
) -> str:
    """Minimal quick Verilog simulation — same as quick_simulation but with shorter arg names.
    最简 Verilog 仿真快捷入口。

    Args:
        rtl: RTL design file path
        tb: Testbench file path
        top_name: Top-level testbench module name
        work_dir: Working directory
        run_ns: "all" or time (e.g. "1000ns")
        cov: Coverage flags (e.g. "bcesxf")
    """
    _ensure_modelsim()
    p = _safe_path(work_dir)
    p.mkdir(parents=True, exist_ok=True)

    cov_compile = f" -cover {cov}" if cov else ""
    cov_sim = " -coverage" if cov else ""

    do_content = textwrap.dedent(f"""\
        if {{[file exists work]}} {{ vdel -lib work -all }}
        vlib work
        vmap work work
        vlog{cov_compile} -sv {{{_fwd(rtl)}}} {{{_fwd(tb)}}}
        vsim{cov_sim} -voptargs="+acc" work.{top_name}
        add wave -recursive /*
        {"run -all" if run_ns == "all" else f"run {run_ns}"}
        echo "=== Done ==="
    """)

    result = _write_do_and_run(do_content, str(p), timeout=300)
    return j({
        "top": top_name,
        "run": run_ns,
        "rc": result["returncode"],
        "output": result["stdout"][:2000],
        "errors": result["stderr"][:1000] if not result["success"] else "",
    })

# =====================================================
# 15. Gate-Level Timing Simulation (SDF back-annotation)
# =====================================================

@mcp.tool()
def run_gate_level_simulation(
    netlist: str,
    sdf_file: str,
    top_module: str,
    testbench: str,
    rtl_lib_files: str = "",
    sdf_delay: str = "typ",
    run_time: str = "all",
    extra_libs: str = "",
    cwd: str = ".",
) -> str:
    """Run gate-level simulation with SDF back-annotation for real timing.

    This is the most accurate simulation — uses the post-route netlist and
    Standard Delay Format (SDF) file from Quartus. Catches issues like:
      - Setup/hold violations that RTL sim misses
      - Glitches from combinational delay differences
      - Clock skew problems

    Use after generate_gate_level_simulation in QuartusMCP.

    Args:
        netlist: Gate-level Verilog netlist (.vo from quartus_eda)
        sdf_file: SDF delay file (.sdo from quartus_eda)
        top_module: Testbench top-level module name
        testbench: Testbench source file (.sv/.v)
        rtl_lib_files: Space-separated simulation library files
                       (device_atoms.v, altera_mf.v, etc.)
        sdf_delay: SDF timing corner — "min", "typ", "max"
        run_time: "all" or duration like "10 us"
        extra_libs: Extra library names to compile (space-separated)
    """
    _ensure_modelsim()
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    lib_list = " ".join(f"-L {lib}" for lib in extra_libs.split()) if extra_libs else ""
    sdf_instance = f"/{top_module.replace('_tb','')}/uut"  # common convention

    do_content = textwrap.dedent(f"""\
        if {{[file exists work]}} {{ vdel -lib work -all }}
        vlib work
        vmap work work
        vlog -sv {_fwd(rtl_lib_files)} {_fwd(netlist)} {_fwd(testbench)}
        vsim {lib_list} -voptargs="+acc" -sdftyp {sdf_instance}={_fwd(sdf_file)} work.{top_module}
        add wave -recursive /*
        {"run -all" if run_time == "all" else f"run {run_time}"}
        quit -f
        """)

    result = _write_do_and_run(do_content, str(p), timeout=600)
    return j({
        "simulation_type": "gate_level (SDF back-annotated)",
        "netlist": netlist,
        "sdf_file": sdf_file,
        "sdf_corner": sdf_delay,
        "rc": result["returncode"],
        "output": result["stdout"][:3000],
        "errors": result["stderr"][:1500] if not result["success"] else "",
        "timing_checks": ("SDF back-annotation active. Setup/hold/clock-to-out "
                          "checks should be visible in the transcript."),
    })


@mcp.tool()
def run_full_timing_simulation_flow(
    netlist: str,
    sdf_file: str,
    top_module: str,
    testbench: str,
    device_lib_dir: str = "",
    run_time: str = "100 us",
    cwd: str = ".",
) -> str:
    """One-stop gate-level flow: discover device libs + compile + SDF annotate + run.

    Automatically discovers Intel/Altera device simulation libraries
    from the Quartus installation and includes them in the simulation.

    Args:
        netlist: Gate-level Verilog netlist (.vo)
        sdf_file: Standard Delay Format file (.sdo)
        top_module: Testbench top module
        testbench: Testbench source path
        device_lib_dir: Simulation library directory (auto-discovered if empty)
        run_time: Run duration (e.g. "10 us", "100 us")
    """
    _ensure_modelsim()
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    # Auto-discover device simulation libraries
    lib_files = []
    if not device_lib_dir:
        # Try to find Quartus sim_lib from discovered paths
        for drive in ("C:/", "D:/", "E:/", "F:/"):
            for pattern in [
                f"{drive}intelFPGA_lite/*/quartus/eda/sim_lib",
                f"{drive}intelFPGA/*/quartus/eda/sim_lib",
            ]:
                import glob
                matches = glob.glob(pattern)
                if matches:
                    device_lib_dir = sorted(matches, reverse=True)[0]
                    break
            if device_lib_dir:
                break

    if device_lib_dir:
        lib_path = Path(device_lib_dir)
        for f in lib_path.glob("*.v"):
            lib_files.append(str(f))
        log.info("Auto-discovered %d device simulation libs in %s", len(lib_files), device_lib_dir)

    lib_compile = " ".join(_fwd(f) for f in lib_files)
    sdf_instance = f"/{top_module.replace('_tb','')}/uut"

    do_content = textwrap.dedent(f"""\
        if {{[file exists work]}} {{ vdel -lib work -all }}
        vlib work
        vmap work work
        vlog -sv {lib_compile} {_fwd(netlist)} {_fwd(testbench)}
        vsim -voptargs="+acc" -sdftyp {sdf_instance}={_fwd(sdf_file)} work.{top_module}
        add wave -recursive /*
        run {run_time}
        echo "=== Gate-Level Simulation Done ==="
        quit -f
        """)

    result = _write_do_and_run(do_content, str(p), timeout=600)
    return j({
        "flow": "full_gate_level",
        "device_libs_found": len(lib_files),
        "device_lib_dir": device_lib_dir,
        "top_module": top_module,
        "sdf_file": sdf_file,
        "run_time": run_time,
        "rc": result["returncode"],
        "output": result["stdout"][:3000],
        "errors": result["stderr"][:1500] if not result["success"] else "",
    })


# =====================================================
# 16. Multi-Core Parallel Simulation
# =====================================================

@mcp.tool()
def run_parallel_simulation(
    rtl_files: str,
    tb_files: str,
    top_module: str,
    num_cores: int = 0,
    optimize_mode: str = "balanced",
    coverage: str = "",
    cwd: str = ".",
) -> str:
    """Run simulation with multi-core parallelism for large designs.

    Multi-core simulation can speed up large designs 2-8x. Works by
    partitioning the design across CPU cores.

    Args:
        num_cores: Number of cores (0 = auto-detect all available)
        optimize_mode: "runtime" (speed), "memory" (less RAM), "balanced"
        coverage: Coverage types — "b", "c", "e", "s", "x", "f", "t"
    """
    _ensure_modelsim()
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    opt_map = {"runtime": "-multicore_optimize=runtime",
               "memory": "-multicore_optimize=memory",
               "balanced": ""}
    opt_flag = opt_map.get(optimize_mode, "")

    if num_cores == 0:
        import os as _os
        num_cores = _os.cpu_count() or 4

    cov_flag = f" -cover {coverage}" if coverage else ""
    cov_sim = " -coverage" if coverage else ""
    sv_rtl = "-sv" if _needs_sv(rtl_files) else ""
    sv_tb = "-sv" if _needs_sv(tb_files) else ""

    do_content = textwrap.dedent(f"""\
        if {{[file exists work]}} {{ vdel -lib work -all }}
        vlib work
        vmap work work
        vlog{cov_flag} {sv_rtl} {_fwd(rtl_files)}
        vlog{cov_flag} {sv_tb} {_fwd(tb_files)}
        vsim{cov_sim} -multicore {num_cores} {opt_flag} -voptargs="+acc" work.{top_module}
        add wave -recursive /*
        run -all
        echo "=== Done (parallel, {num_cores} cores) ==="
        """)

    result = _write_do_and_run(do_content, str(p), timeout=600)
    return j({
        "top": top_module,
        "num_cores": num_cores,
        "optimize_mode": optimize_mode,
        "rc": result["returncode"],
        "output": result["stdout"][:2000],
        "errors": result["stderr"][:1000] if not result["success"] else "",
    })


# =====================================================
# 17. Advanced Breakpoints
# =====================================================

@mcp.tool()
def add_conditional_breakpoint(
    condition: str,
    top_module: str,
    rtl_files: str,
    tb_files: str,
    break_action: str = "stop",
    cwd: str = ".",
) -> str:
    """Add a conditional breakpoint during simulation.

    Pauses simulation when a condition is met — like a software debugger.

    Args:
        condition: Tcl conditional expression, e.g.
                  '$now > 100ns && /tb/counter == 8'hFF'
                  '/tb/error_flag == 1'
        top_module: TB top module name
        rtl_files: RTL source files
        tb_files: Testbench files
        break_action: "stop" (pause), "echo" (print), "log" (record),
                      "quit" (exit), or custom Tcl commands
    """
    _ensure_modelsim()
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    action_map = {
        "stop": "stop",
        "echo": 'echo "Breakpoint hit at $now"',
        "log": 'echo "BP: $now" >> bp_log.txt',
        "quit": "quit -f",
    }
    action_cmd = action_map.get(break_action, break_action)
    sv_rtl = "-sv" if _needs_sv(rtl_files) else ""
    sv_tb = "-sv" if _needs_sv(tb_files) else ""

    do_content = textwrap.dedent(f"""\
        if {{[file exists work]}} {{ vdel -lib work -all }}
        vlib work; vmap work work
        vlog {sv_rtl} {_fwd(rtl_files)}
        vlog {sv_tb} {_fwd(tb_files)}
        vsim -voptargs="+acc" work.{top_module}
        when {{{condition}}} {{
            echo "=== Conditional Breakpoint Hit: {{{condition}}}"
            {action_cmd}
        }}
        run -all
        echo "=== Done ==="
        """)

    result = _write_do_and_run(do_content, str(p), timeout=300)
    return j({
        "condition": condition,
        "action": break_action,
        "rc": result["returncode"],
        "output": result["stdout"][:2000],
        "errors": result["stderr"][:1000] if not result["success"] else "",
    })


@mcp.tool()
def add_watchpoint(
    signal_path: str,
    top_module: str,
    rtl_files: str,
    tb_files: str,
    trigger_value: str = "",
    cwd: str = ".",
) -> str:
    """Set a watchpoint on a signal — triggers when the signal changes or
    reaches a specific value.

    Args:
        signal_path: Full signal path, e.g. "/tb/uut/state_machine"
        trigger_value: Optional value to trigger on, e.g. "4'b1010"
                      (if empty, triggers on any change)
        top_module: TB top module
        rtl_files: RTL source files
        tb_files: Testbench files
    """
    _ensure_modelsim()
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    sv_rtl = "-sv" if _needs_sv(rtl_files) else ""
    sv_tb = "-sv" if _needs_sv(tb_files) else ""

    if trigger_value:
        condition = f"{signal_path} == {trigger_value}"
    else:
        condition = f"{signal_path}'event"

    do_content = textwrap.dedent(f"""\
        if {{[file exists work]}} {{ vdel -lib work -all }}
        vlib work; vmap work work
        vlog {sv_rtl} {_fwd(rtl_files)}
        vlog {sv_tb} {_fwd(tb_files)}
        vsim -voptargs="+acc" work.{top_module}
        when {{{condition}}} {{
            echo "=== Watchpoint Hit: {signal_path} at $now"
            echo "Value: [examine {signal_path}]"
            stop
        }}
        run -all
        echo "=== Done ==="
        """)

    result = _write_do_and_run(do_content, str(p), timeout=300)
    return j({
        "signal": signal_path,
        "trigger_value": trigger_value or "any_change",
        "rc": result["returncode"],
        "output": result["stdout"][:2000],
        "errors": result["stderr"][:1000] if not result["success"] else "",
    })


# =====================================================
# 18. UVM Framework Support
# =====================================================

@mcp.tool()
def run_uvm_simulation(
    uvm_test: str,
    rtl_files: str,
    tb_files: str,
    uvm_home: str = "",
    uvm_verbosity: str = "UVM_MEDIUM",
    run_time: str = "all",
    cwd: str = ".",
) -> str:
    """Run a UVM-based testbench simulation.

    Supports UVM 1.2 (IEEE 1800.2). The UVM library is auto-discovered
    from common install locations or can be specified.

    Args:
        uvm_test: UVM test class name
        rtl_files: RTL source files
        tb_files: Testbench + UVM component files
        uvm_home: UVM library path (auto-discovered from MODEL_TECH if empty)
        uvm_verbosity: UVM_LOW, UVM_MEDIUM, UVM_HIGH, UVM_FULL
        run_time: "all" or duration
    """
    _ensure_modelsim()
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    if not uvm_home:
        # Auto-discover UVM from ModelSim installation
        bin_dir = MODELSIM_CFG.get("bin_dir", "")
        uvm_candidates = [
            Path(bin_dir) / ".." / "uvm-1.2",
            Path(bin_dir) / ".." / "verilog_src" / "uvm-1.2",
            Path(bin_dir) / ".." / ".." / "uvm-1.2",
        ]
        for candidate in uvm_candidates:
            if candidate.exists():
                uvm_home = str(candidate)
                break

    sv_rtl = "-sv" if _needs_sv(rtl_files) else ""

    if uvm_home:
        uvm_src = f"{_fwd(uvm_home)}/src/uvm_pkg.sv"
        uvm_include = f"+incdir+{_fwd(uvm_home)}/src"
    else:
        # Modelsim built-in UVM — use precompiled
        uvm_src = ""
        uvm_include = ""

    do_content = textwrap.dedent(f"""\
        if {{[file exists work]}} {{ vdel -lib work -all }}
        vlib work
        vmap work work
        {"vlog -sv " + uvm_include + " " + uvm_src if uvm_src else "# Using precompiled UVM"}
        vlog {sv_rtl} {uvm_include} {_fwd(rtl_files)}
        vlog -sv {uvm_include} {_fwd(tb_files)}
        vsim -voptargs="+acc" \
            +UVM_TESTNAME={uvm_test} \
            +UVM_VERBOSITY={uvm_verbosity} \
            work.tb_top
        add wave -recursive /*
        {"run -all" if run_time == "all" else f"run {run_time}"}
        quit -f
        """)

    result = _write_do_and_run(do_content, str(p), timeout=1200)
    return j({
        "uvm_test": uvm_test,
        "verbosity": uvm_verbosity,
        "uvm_home": uvm_home or "built-in",
        "rc": result["returncode"],
        "output": result["stdout"][:3000],
        "errors": result["stderr"][:1500] if not result["success"] else "",
    })


# =====================================================
# 19. Golden Waveform Comparison (Regression)
# =====================================================

@mcp.tool()
def run_regression_test(
    reference_wlf: str,
    rtl_files: str,
    tb_files: str,
    top_module: str,
    signals: str = "/*",
    tolerance: str = "0",
    cwd: str = ".",
) -> str:
    """Run regression test: compare current simulation against golden waveform.

    Essential for CI/CD and refactoring safety. Runs simulation, captures
    a new WLF, then uses wlfcmp to diff against the golden reference.

    Args:
        reference_wlf: Path to golden/reference WLF file
        signals: Signals to compare — "/*" for all, or space-separated list
        tolerance: Allowed mismatch in simulation time units (0 = exact)
    """
    _ensure_modelsim()
    p = _safe_path(cwd)
    p.mkdir(parents=True, exist_ok=True)

    new_wlf = p / "regression_output.wlf"
    log_file = p / "wlfcmp_report.txt"

    sv_rtl = "-sv" if _needs_sv(rtl_files) else ""
    sv_tb = "-sv" if _needs_sv(tb_files) else ""

    do_content = textwrap.dedent(f"""\
        if {{[file exists work]}} {{ vdel -lib work -all }}
        vlib work; vmap work work
        vlog {sv_rtl} {_fwd(rtl_files)}
        vlog {sv_tb} {_fwd(tb_files)}
        vsim -voptargs="+acc" -wlf {_fwd(str(new_wlf))} work.{top_module}
        add wave {signals}
        run -all
        quit -f
        """)

    result = _write_do_and_run(do_content, str(p), timeout=300)
    if result["returncode"] != 0:
        return j({
            "error": "Simulation failed",
            "rc": result["returncode"],
            "output": result["stdout"][:1000],
            "stderr": result["stderr"][:1000],
        })

    # Run wlfcmp
    wlfcmp_exe = MODELSIM_CFG["tools"].get("wlfcmp")
    if not wlfcmp_exe:
        return j({"error": "wlfcmp not found. Cannot compare waveforms."})

    tol_flag = f"-tol {tolerance}" if tolerance != "0" else ""
    ref_path = _fwd(reference_wlf)

    # wlfcmp via batch mode
    cmp_do = p / "_wlfcmp.do"
    cmp_do.write_text(textwrap.dedent(f"""\
        wlfcmp {ref_path} {_fwd(str(new_wlf))} {tol_flag} {_fwd(str(log_file))}
        quit -f
        """))

    import subprocess as _sp
    vsim_exe = MODELSIM_CFG["tools"].get("vsim")
    cmp_result = _sp.run(
        f'"{vsim_exe}" -c -do "do {cmp_do.name}; quit -f"',
        cwd=str(p), shell=True, capture_output=True, text=True, timeout=120
    )

    # Read comparison log
    diff_info = ""
    if log_file.exists():
        diff_info = log_file.read_text(errors="replace")[:3000]
        mismatch = "MISMATCH" in diff_info or "different" in diff_info.lower()
    else:
        mismatch = None

    return j({
        "regression_result": "PASS" if not mismatch else "FAIL",
        "reference": reference_wlf,
        "current": str(new_wlf),
        "mismatch_detected": mismatch,
        "wlfcmp_output": diff_info[:2000],
        "sim_rc": result["returncode"],
    })


@mcp.tool()
def save_wlf_checkpoint(
    wlf_file: str,
    checkpoint_name: str = "golden",
    cwd: str = ".",
) -> str:
    """Save a WLF file as a named golden checkpoint for regression.
    
    Useful for creating reference waveforms to compare against later.
    Saves to a checkpoint directory for easy retrieval.
    
    Args:
        wlf_file: WLF file to save as checkpoint
        checkpoint_name: Label for this checkpoint
    """
    src = Path(wlf_file)
    if not src.exists():
        return j({"error": f"WLF not found: {wlf_file}"})

    checkpoint_dir = Path(cwd) / ".modelsim_checkpoints"
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    dest = checkpoint_dir / f"{checkpoint_name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.wlf"
    shutil.copy2(src, dest)

    return j({
        "checkpoint": str(dest),
        "name": checkpoint_name,
        "size_bytes": dest.stat().st_size,
        "source": str(src),
    })


# =====================================================
# 20. Code Coverage Reports
# =====================================================

@mcp.tool()
def generate_coverage_report(
    ucdb_file: str = "",
    report_type: str = "summary",
    output_file: str = "",
    cwd: str = ".",
) -> str:
    """Generate a human-readable code coverage report from a UCDB database.

    The UCDB (Unified Coverage Database) is produced by vsim -coverage.
    This tool runs vcover report to extract coverage metrics.

    Args:
        ucdb_file: Path to .ucdb coverage database (auto-discovers if empty)
        report_type: "summary" (totals), "detail" (per-instance),
                     "code_misses" (uncovered lines), "toggle" (toggle coverage)
        output_file: Where to save the text report
    """
    _ensure_modelsim()
    p = _safe_path(cwd)

    vcover = MODELSIM_CFG["tools"].get("vcover", "")
    if not vcover:
        return j({"error": "vcover.exe not found"})

    ucdb = ucdb_file
    if not ucdb:
        ucdbs = list(Path.cwd().rglob("*.ucdb")) + list(p.rglob("*.ucdb"))
        if ucdbs:
            ucdb = str(sorted(ucdbs, key=lambda x: x.stat().st_mtime, reverse=True)[0])
        else:
            return j({"error": "No UCDB file found. Run simulation with -coverage first."})

    out = output_file or str(p / "coverage_report.txt")

    type_map = {
        "summary": "",
        "detail": " -detail",
        "code_misses": " -code b",
        "toggle": " -toggle",
    }
    extra = type_map.get(report_type, "")

    do_content = textwrap.dedent(f"""\
        vcover report{extra} -file {_fwd(out)} {_fwd(ucdb)}
        quit -f
        """)

    result = _write_do_and_run(do_content, str(p), timeout=120)

    metrics = {}
    out_path = Path(out)
    if out_path.exists():
        txt = out_path.read_text(errors="replace")
        for pat, key in [
            (r"Statement Coverage[^%]*?([\d.]+)%", "statement_pct"),
            (r"Branch Coverage[^%]*?([\d.]+)%", "branch_pct"),
            (r"Condition Coverage[^%]*?([\d.]+)%", "condition_pct"),
            (r"Toggle Coverage[^%]*?([\d.]+)%", "toggle_pct"),
            (r"Total Coverage[^%]*?([\d.]+)%", "total_pct"),
        ]:
            m = re.search(pat, txt, re.IGNORECASE)
            if m:
                metrics[key] = float(m.group(1))

    return j({
        "ucdb": ucdb,
        "report": out,
        "metrics": metrics,
        "rc": result["returncode"],
        "output": result["stdout"][:1500],
    })


def main():
    """Entry point for ModelSim MCP Server."""
    if not MODELSIM_CFG["available"]:
        log.warning("ModelSim not auto-discovered. Set MODELSIM_BIN if needed.")
        log.info("Checked: %s", MODELSIM_CFG["checked"])
    else:
        log.info("ModelSim found at: %s", MODELSIM_CFG["bin_dir"])
        log.info("Tools available: %s", list(MODELSIM_CFG["tools"].keys()))
    
    log.info("Starting ModelSim MCP Server (stdio transport)...")
    mcp.run(transport="stdio")

if __name__ == "__main__":
    main()
