"""Long-lived stdio JSON-Lines RPC worker for DiveFuzz candidate generation and VCS+Spike difftest."""

import argparse
from concurrent.futures import ProcessPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter

from run_precov_difftest import DIVEFUZZ, DUTS, SPIKE_ENGINE_AVAILABLE, WORKSPACE, run_case
from run_precov_enhanced import _TemplateProxy, _generate_candidate_worker

sys.path.insert(0, str(WORKSPACE / "dv/convergence"))
from stdio_rpc import isolated_rpc_stdout, serve_stdio_rpc  # noqa: E402


def main():
    with isolated_rpc_stdout() as rpc_out:
        parser = argparse.ArgumentParser(description="DiveFuzz RPC worker for MultiFuzz orchestrator")
        parser.add_argument("dut", choices=DUTS)
        parser.add_argument("--work-dir", type=Path, required=True)
        parser.add_argument("--reuse-build-dir", type=Path, required=True)
        parser.add_argument("--simv-wall-seconds", type=int, default=180)
        parser.add_argument("--gen-workers", type=int, default=2)
        args = parser.parse_args()

        if not SPIKE_ENGINE_AVAILABLE:
            raise RuntimeError("DiveFuzz Spike engine is unavailable")

        dut = args.dut
        work_dir = args.work_dir.resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
        candidates_root = work_dir / "candidates"
        candidates_root.mkdir(exist_ok=True)
        scratch = work_dir / "tmp"
        scratch.mkdir(exist_ok=True)

        build_dir = args.reuse_build_dir.resolve(strict=True)
        if not (build_dir / "points.xz").is_file() or not (build_dir / "simv").is_file():
            raise ValueError(f"Incomplete DiveFuzz build: {build_dir}")

        env = dict(
            os.environ,
            TMPDIR=str(scratch),
            PYTHONDONTWRITEBYTECODE="1",
            PRECOV_CONVERGENCE="1",
            PRECOV_C910_MANAGED_TIMEOUT="1",
            PRECOV_VCS_CAPTURE_CACHE="1",
            PRECOV_SIMV_WALL_SECONDS=str(args.simv_wall_seconds),
        )
        boost_lib = DIVEFUZZ / "outputs/boost/usr/lib64"
        if boost_lib.is_dir():
            existing_ld = env.get("LD_LIBRARY_PATH", "")
            env["LD_LIBRARY_PATH"] = f"{boost_lib}:{existing_ld}" if existing_ld else str(boost_lib)
        if dut == "rocket":
            env.setdefault("ROCKET_TEST_ENV", str(WORKSPACE / "dv/out/builds/rocket/test-env"))
        if dut == "c910" and not Path(env.get("TOOL_EXTENSION", "")).joinpath("riscv64-unknown-elf-gcc").is_file():
            env.pop("TOOL_EXTENSION", None)

        spike = DIVEFUZZ / "ref/riscv-isa-sim-adapter/build/spike"
        preprocess = "rocket_expand" if dut == "rocket" else "none"
        pool = ProcessPoolExecutor(max_workers=max(1, args.gen_workers)) if args.gen_workers > 1 else None

        def dispatch(req: dict) -> dict:
            cmd = req["cmd"]
            if cmd == "ping":
                return {"ok": True, "points": str((build_dir / "points.xz").resolve())}
            if cmd == "generate":
                seeds = req["seeds"]
                t0 = perf_counter()
                tasks = [(dut, int(s), str(candidates_root / f"seed-{int(s)}")) for s in seeds]
                records = list(pool.map(_generate_candidate_worker, tasks)) if (pool and len(tasks) > 1) else [
                    _generate_candidate_worker(t) for t in tasks
                ]
                out_items = []
                for rec in records:
                    cdir = candidates_root / f"seed-{rec['seed']}"
                    out_items.append({
                        "case_id": f"div_{rec['seed']}",
                        "seed": rec["seed"],
                        "candidate_dir": str(cdir.resolve()),
                        "asm_path": str((cdir / rec["asm"]).resolve()),
                        "preprocess": preprocess,
                    })
                return {"ok": True, "candidates": out_items, "seconds": perf_counter() - t0}
            if cmd == "simulate":
                cdir = Path(req["candidate_dir"]).resolve(strict=True)
                meta = json.loads((cdir / "candidate.json").read_text(encoding="utf-8"))
                sim_dir = cdir / "simulation"
                sim_dir.mkdir(exist_ok=True)
                vcs_out = sim_dir / "vcs"
                template = _TemplateProxy(meta["arch_bits"], meta["isa"])
                t0 = perf_counter()
                passed, err = True, None
                try:
                    run_case(
                        dut,
                        build_dir,
                        sim_dir,
                        template,
                        spike,
                        env,
                        env,
                        cdir / meta["asm"],
                        vcs_out,
                        tuple(meta["probe_names"]),
                        meta["vendor_expected"],
                    )
                except (ValueError, subprocess.SubprocessError, OSError) as exc:
                    passed, err = False, f"{type(exc).__name__}: {exc}"
                hits = vcs_out / "hits.bin"
                return {
                    "ok": True,
                    "status": "passed" if (passed and hits.is_file()) else "failed",
                    "output_dir": str(vcs_out),
                    "hits_path": str(hits.resolve()) if (passed and hits.is_file()) else None,
                    "error": err,
                    "seconds": perf_counter() - t0,
                }
            if cmd == "shutdown":
                return {"ok": True, "shutdown": True}
            return {"ok": False, "error": f"Unknown cmd: {cmd}"}

        try:
            serve_stdio_rpc(dispatch, rpc_out=rpc_out)
        finally:
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)


if __name__ == "__main__":
    main()
