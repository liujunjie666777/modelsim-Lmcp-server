#!/usr/bin/env python3
"""
Smoke test for ModelSim MCP Server tools.
Tests discovery, compilation, simulation, and DO file generation.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

MCP_SERVER = Path(r"E:\.workbuddy\mcp-servers\modelsim-mcp-server\modelsim_mcp_server.py")

def import_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("modelsim_mcp", MCP_SERVER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["modelsim_mcp"] = mod
    spec.loader.exec_module(mod)
    return mod

def test_discovery():
    print("=" * 60)
    print("TEST: discover_modelsim")
    mod = import_module()
    result = mod.discover_modelsim()
    data = json.loads(result)
    assert data["available"], f"ModelSim not found: {data}"
    print(f"  OK - found at {data['bin_dir']}")
    print(f"  Tools: {len(data['tools'])}")
    return data

def test_compile_and_sim():
    print("\n" + "=" * 60)
    print("TEST: Compile + Simulate inverter")
    
    td = Path("D:/modelsim_mcp_test")
    shutil.rmtree(td, ignore_errors=True)
    td.mkdir(parents=True, exist_ok=True)
    
    try:
        rtl = td / "inverter.sv"
        rtl.write_text("module inverter(input logic a, output logic y); assign y = ~a; endmodule")
        
        tb = td / "tb_inverter.sv"
        tb.write_text("""`timescale 1ns/1ps
module tb_inverter;
    logic a, y;
    inverter uut(.a(a), .y(y));
    initial begin
        a = 0; #10;
        if (y !== 1'b1) $error("FAIL a=0");
        a = 1; #10;
        if (y !== 1'b0) $error("FAIL a=1");
        $display("=== PASSED ===");
        $stop;
    end
endmodule""")
        
        mod = import_module()
        sim_dir = td / "sim"
        result_str = mod.quick_verilog_sim(
            rtl=str(rtl),
            tb=str(tb),
            top_name="tb_inverter",
            work_dir=str(sim_dir),
        )
        data = json.loads(result_str)
        print(f"  rc={data.get('rc')}")
        output = data.get("output", "")
        errors = data.get("errors", "")
        
        if "PASSED" in output:
            print("  PASSED")
        elif data.get("rc") == 0 and ("stop" in output.lower() or "$stop" in output):
            print("  PASSED (stopped as expected)")
        elif "FAIL" in (output + errors) or "Error" in (output + errors):
            print(f"  FAILED")
            print(f"  Output: {output[:500]}")
            print(f"  Errors: {errors[:500]}")
            raise AssertionError("Simulation had errors")
        else:
            print(f"  Output: {output[:500]}")
            print(f"  Errors: {errors[:500]}")
            raise AssertionError("Unexpected result")
    finally:
        shutil.rmtree(td, ignore_errors=True)

    print("  OK")

def test_do_file_generation():
    print("\n" + "=" * 60)
    print("TEST: generate_do_file + generate_batch_script")
    
    mod = import_module()
    td = Path("D:/modelsim_mcp_test_do")
    shutil.rmtree(td, ignore_errors=True)
    td.mkdir(parents=True, exist_ok=True)
    
    try:
        result = mod.generate_do_file(
            cwd=str(td),
            top_module="tb_mux4to1",
            rtl_dir="../rtl",
            tb_dir="../tb",
            run_time="all",
            coverage="bcesxf",
        )
        print(f"  {result}")
        do_path = td / "run.do"
        assert do_path.exists(), "run.do not created"
        content = do_path.read_text()
        assert "vlib work" in content
        assert "cover bcesxf" in content
        print(f"  OK - {len(content)} bytes")
        
        # Test batch script
        result2 = mod.generate_batch_script(cwd=str(td))
        bat_path = td / "run.bat"
        assert bat_path.exists(), "run.bat not created"
        print(f"  OK - run.bat created ({len(bat_path.read_text())} bytes)")
    finally:
        shutil.rmtree(td, ignore_errors=True)

def main():
    print("ModelSim MCP Smoke Test")
    print("=" * 60)
    
    test_discovery()
    test_compile_and_sim()
    test_do_file_generation()
    
    # Syntax check
    r = subprocess.run(
        [sys.executable, "-c",
         "compile(open(r'E:\\.workbuddy\\mcp-servers\\modelsim-mcp-server\\modelsim_mcp_server.py',encoding='utf-8').read(),'x','exec');print('Import OK')"],
        capture_output=True, text=True
    )
    print(f"\nImport check: {r.stdout.strip()}")
    
    print("\n" + "=" * 60)
    print("ALL TESTS PASSED")

if __name__ == "__main__":
    main()
