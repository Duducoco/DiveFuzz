"""PreCov-enhanced (and matched vanilla A/B) DiveFuzz runner with convergence instrumentation."""

import argparse
from concurrent.futures import ProcessPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter

from run_precov_convergence import Measurement, layout, receipt, stage_build
from run_precov_difftest import (
    DIVEFUZZ,
    DUTS,
    MORFUZZ_MONITORS,
    SPIKE_ENGINE_AVAILABLE,
    WORKSPACE,
    extension_probes,
    generate_payload,
    run_case,
    vendor_probes,
)


def _generate_candidate_worker(task):
    """Generate DiveFuzz payload + wrapped .S for one seed without running VCS."""
    dut, seed, candidate_dir_str = task
    candidate_dir = Path(candidate_dir_str)
    meta_path = candidate_dir / "candidate.json"
    if meta_path.is_file():
        return json.loads(meta_path.read_text(encoding="utf-8"))

    candidate_dir.mkdir(parents=True, exist_ok=True)
    generated_dir = candidate_dir / "generated"
    started = perf_counter()
    arch_bits = 32 if dut == "VexRiscv" else 64
    template, payload = generate_payload(generated_dir, arch_bits, seed)
    adapter = "genfull" if dut == "VexRiscv" else dut
    wrapper = (MORFUZZ_MONITORS / f"{adapter}.S").read_text(encoding="utf-8")
    probes, probe_names = extension_probes(template.arch_bits, seed)
    vendor, vendor_data, vendor_expected = vendor_probes(dut, seed)
    wrapper = wrapper.replace('    .include "payload.inc"', f"{payload}\n{probes}\n{vendor}")
    source = candidate_dir / "divefuzz.S"
    source.write_text(
        wrapper + f"\n.section .data\n.balign 4\ndivefuzz_scratch: .word 0\n{vendor_data}\n",
        encoding="utf-8",
    )
    record = {
        "case_id": f"seed-{seed}",
        "dut": dut,
        "seed": seed,
        "arch_bits": arch_bits,
        "isa": template.isa,
        "asm": source.name,
        "probe_names": list(probe_names),
        "vendor_expected": vendor_expected,
        "gen_seconds": perf_counter() - started,
    }
    receipt.save(meta_path, record)
    return record


class _TemplateProxy:
    def __init__(self, arch_bits: int, isa: str):
        self.arch_bits = arch_bits
        self.isa = isa


def run_campaign(args):
    if not SPIKE_ENGINE_AVAILABLE:
        raise RuntimeError("DiveFuzz Spike engine is unavailable")
    dut = args.dut
    method = "divefuzz_precov" if args.precov_advisor else "divefuzz"
    exp_root = args.experiment_root.resolve(strict=True)
    run_root = exp_root / "runs" / dut / method / f"seed-{args.campaign_seed}"
    run_root.mkdir(parents=True, exist_ok=True)

    with (run_root / ".campaign.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _run_locked(args, dut, method, exp_root, run_root)


def _run_locked(args, dut: str, method: str, exp_root: Path, run_root: Path):
    scratch = run_root / "tmp"
    scratch.mkdir(exist_ok=True)
    os.environ.update(TMPDIR=str(scratch), PYTHONDONTWRITEBYTECODE="1")
    env = dict(
        os.environ,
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
    build_dir = run_root / "vcs-build/build"
    if not (build_dir / "points.xz").is_file():
        if args.reuse_build_dir is not None:
            src_build = args.reuse_build_dir.resolve(strict=True)
            build_dir.parent.mkdir(parents=True, exist_ok=True)
            build_dir.symlink_to(src_build, target_is_directory=True)
        elif args.trace_builds is not None:
            build_dir = stage_build(dut, run_root / "vcs-build", args.trace_builds.resolve(strict=True), env)
        else:
            raise ValueError("Provide --reuse-build-dir or --trace-builds")

    sys.path.insert(0, str(WORKSPACE / "dv/convergence"))
    import advisor_client

    layout.register(exp_root, method, build_dir / "points.xz", run_root, dut=dut)
    receipt.resume_clock(run_root) if (run_root / "workload.json").exists() else receipt.clock(run_root)
    measurement = Measurement(run_root)

    native_dir = run_root / "native"
    candidates_root = native_dir / "candidates"
    candidates_root.mkdir(parents=True, exist_ok=True)

    state_file = native_dir / "campaign-state.json"
    if state_file.is_file():
        state = receipt.read(state_file)
        next_seed = state["next_seed"]
        completed = state["completed"]
        prepared_meta = state["prepared_meta"]
        timing = state["timing"]
    else:
        next_seed = args.seed_start
        completed = []
        prepared_meta = {}
        timing = {
            "gen_wall_seconds": 0.0,
            "register_seconds": 0.0,
            "propose_seconds": 0.0,
            "vcs_wall_seconds": 0.0,
            "observe_seconds": 0.0,
            "generated_candidates": 0,
            "excluded_candidates": 0,
        }

    if len(completed) >= args.budget:
        print(f"{dut} {method}: already reached budget {args.budget}", flush=True)
        return 0

    preprocess_mode = "rocket_expand" if dut == "rocket" else "none"
    advisor_ctx = None
    if args.precov_advisor:
        use_root = args.use_root_target or (dut == "VexRiscv")
        active_limit = args.active_limit if args.active_limit is not None else (1 if use_root else 3)
        advisor_ctx = advisor_client.AdvisorClient(
            dut=dut,
            state_dir=native_dir / "advisor-state",
            budget=args.budget,
            corpus=args.corpus,
            checkpoint=args.checkpoint,
            source_points=build_dir / "points.xz",
            source_method=method,
            device=args.device,
            graph_workers=args.graph_workers,
            use_root_target=use_root,
            active_limit=active_limit,
            rotation_window=args.rotation_window,
            reference_limit=args.reference_limit,
            entropy_weight=args.entropy_weight,
            stderr_log=native_dir / "advisor.stderr.log",
        )

    gen_pool = ProcessPoolExecutor(max_workers=max(1, args.gen_workers)) if args.precov_advisor else None
    try:
        for step in range(len(completed) + 1, args.budget + 1):
            if advisor_ctx is not None:
                batch_seeds = list(range(next_seed, next_seed + args.oversample))
                next_seed += args.oversample
                tasks = [(dut, s, str(candidates_root / f"seed-{s}")) for s in batch_seeds]
                t0 = perf_counter()
                records = list(gen_pool.map(_generate_candidate_worker, tasks))
                timing["gen_wall_seconds"] += perf_counter() - t0
                timing["generated_candidates"] += len(records)

                reg_payload = []
                for rec in records:
                    prepared_meta[rec["case_id"]] = rec
                    reg_payload.append({
                        "case_id": rec["case_id"],
                        "asm_path": str((candidates_root / rec["case_id"] / rec["asm"]).resolve()),
                        "family": "divefuzz",
                        "preprocess": preprocess_mode,
                    })
                t0 = perf_counter()
                reg_resp = advisor_ctx.register(reg_payload)
                timing["register_seconds"] += perf_counter() - t0
                timing["excluded_candidates"] += len(reg_resp["excluded"])

                t0 = perf_counter()
                dec = advisor_ctx.propose()
                timing["propose_seconds"] += perf_counter() - t0
                if "stop" in dec:
                    print(f"{dut} {method}: advisor stop={dec['stop']} at step {step}", flush=True)
                    break
                case_id = dec["case_id"]
                meta = prepared_meta[case_id]
                seed = meta["seed"]
            else:
                seed = next_seed
                next_seed += 1
                t0 = perf_counter()
                meta = _generate_candidate_worker((dut, seed, str(candidates_root / f"seed-{seed}")))
                timing["gen_wall_seconds"] += perf_counter() - t0
                timing["generated_candidates"] += 1
                case_id = meta["case_id"]
                prepared_meta[case_id] = meta

            case_dir = candidates_root / case_id
            sim_dir = case_dir / "simulation"
            sim_dir.mkdir(exist_ok=True)
            vcs_out = sim_dir / "vcs"
            source_asm = case_dir / meta["asm"]
            template = _TemplateProxy(meta["arch_bits"], meta["isa"])

            receipt_path = measurement.start(vcs_out, seed)
            t0 = perf_counter()
            sim_status = "passed"
            try:
                run_case(
                    dut,
                    build_dir,
                    sim_dir,
                    template,
                    spike,
                    env,
                    env,
                    source_asm,
                    vcs_out,
                    tuple(meta["probe_names"]),
                    meta["vendor_expected"],
                )
            except (ValueError, subprocess.SubprocessError, OSError) as error:
                sim_status = "failed"
                print(f"{dut} {method} step={step} {case_id} FAIL: {error}", file=sys.stderr, flush=True)
            timing["vcs_wall_seconds"] += perf_counter() - t0

            hits_path = vcs_out / "hits.bin"
            measurement.finish(
                receipt_path,
                vcs_out,
                sim_status,
                hits_path if (sim_status == "passed" and hits_path.is_file()) else None,
            )
            final_status = receipt.read(receipt_path)["status"]

            if advisor_ctx is not None:
                t0 = perf_counter()
                obs = advisor_ctx.observe(
                    case_id,
                    final_status,
                    hits_path if (final_status == "passed" and hits_path.is_file()) else None,
                )
                timing["observe_seconds"] += perf_counter() - t0
                if step % 10 == 0 or step == args.budget or step <= 5:
                    pct = obs.get("covered_pct", {})
                    print(
                        f"{dut} {method} [{step}/{args.budget}] {case_id} ({final_status}) "
                        f"L={pct.get('line', 0):.2f}% B={pct.get('branch', 0):.2f}% "
                        f"C={pct.get('condition', 0):.2f}% T={pct.get('toggle', 0):.2f}%",
                        flush=True,
                    )
            else:
                if step % 10 == 0 or step == args.budget or step <= 5:
                    print(f"{dut} {method} [{step}/{args.budget}] {case_id} ({final_status})", flush=True)

            completed.append({"step": step, "case_id": case_id, "seed": seed, "status": final_status})
            receipt.save(
                state_file,
                {
                    "next_seed": next_seed,
                    "completed": completed,
                    "prepared_meta": prepared_meta,
                    "timing": timing,
                },
            )

        if advisor_ctx is not None:
            timing["advisor_stats"] = advisor_ctx.stats()
        receipt.save(native_dir / "timing-breakdown.json", timing)
    finally:
        if gen_pool is not None:
            gen_pool.shutdown(wait=True, cancel_futures=True)
        if advisor_ctx is not None:
            advisor_ctx.close()
    return 0


def main():
    parser = argparse.ArgumentParser(description="Run DiveFuzz vanilla or PreCov-enhanced convergence campaign")
    parser.add_argument("dut", choices=DUTS)
    parser.add_argument("--experiment-root", type=Path, required=True)
    parser.add_argument("--campaign-seed", type=int, default=911)
    parser.add_argument("--seed-start", type=int, default=911000)
    parser.add_argument("--budget", type=int, required=True)
    parser.add_argument("--reuse-build-dir", type=Path, help="existing DiveFuzz build/ dir containing simv & points.xz")
    parser.add_argument("--trace-builds", type=Path)
    parser.add_argument("--simv-wall-seconds", type=int, default=180)
    parser.add_argument("--precov-advisor", action="store_true")
    parser.add_argument("--oversample", type=int, default=4)
    parser.add_argument("--gen-workers", type=int, default=4)
    parser.add_argument("--graph-workers", type=int, default=4)
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--corpus", type=Path)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--use-root-target", action="store_true")
    parser.add_argument("--active-limit", type=int)
    parser.add_argument("--rotation-window", type=int, default=10)
    parser.add_argument("--reference-limit", type=int, default=8)
    parser.add_argument("--entropy-weight", type=float, default=0.1)
    args = parser.parse_args()
    raise SystemExit(run_campaign(args))


if __name__ == "__main__":
    main()
