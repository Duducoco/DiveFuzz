import argparse
from concurrent.futures import ProcessPoolExecutor
import fcntl
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import time
import tomllib

from run_precov_convergence import (
    BASELINES,
    METHOD,
    Measurement,
    layout,
    receipt,
    report,
    stage_build,
)
from run_precov_difftest import DIVEFUZZ, DUTS, SPIKE_ENGINE_AVAILABLE, generate_payload, run_dut


def sha(path):
    return sha256(path.read_bytes()).hexdigest()


def archive_source(run, seed, output):
    target = run / "native" / f"seed-{seed}"
    assembly = output / "program.S"
    archive = target / "source.json"
    source = {"seed": seed, "program": str(assembly.relative_to(target)), "sha256": sha(assembly)}
    if archive.exists() and receipt.read(archive)["sha256"] != source["sha256"]:
        raise ValueError(f"Seed generated different VCS input: {assembly}")
    receipt.save(archive, source)


def resume(run):
    completed = set()
    for path in sorted((run / "attempts").glob("*.json")):
        entry = receipt.read(path)
        if entry["status"] in {"started", "instrumentation_failed"}:
            entry.update(status="interrupted", finished_ns=time.time_ns(),
                         finished_monotonic_ns=time.monotonic_ns())
            receipt.save(path, entry)
        elif entry["status"] != "interrupted" and (
                entry["simv_seconds"] is not None or entry["status"] == "timeout"):
            archive_source(run, entry["native_seed"], run / entry["output"])
            completed.add(entry["native_seed"])
    return completed


def run_campaign(root, dut, campaign, build_root, seeds, limit, timeout):
    run = root / "runs" / dut / METHOD / campaign
    run.mkdir(parents=True, exist_ok=True)
    with (run / ".campaign.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return run_locked(root, run, dut, build_root, seeds, limit, timeout)


def run_locked(root, run, dut, build_root, seeds, limit, timeout):
    scratch = run / "tmp"
    scratch.mkdir(exist_ok=True)
    os.environ.update(TMPDIR=str(scratch), PYTHONDONTWRITEBYTECODE="1")
    os.chdir(run)
    env = dict(os.environ, PRECOV_CONVERGENCE="1", PRECOV_C910_MANAGED_TIMEOUT="1",
               PRECOV_VCS_CAPTURE_CACHE="1", PRECOV_SIMV_WALL_SECONDS=str(timeout))
    spike = DIVEFUZZ / "ref/riscv-isa-sim-adapter/build/spike"
    build = run / "vcs-build/build"
    if not (build / "points.xz").is_file():
        build = stage_build(dut, run / "vcs-build", build_root, env)
    identity = {"dut": dut, "seed_first": seeds.start, "seed_last": seeds.stop - 1,
                "simv_wall_seconds": timeout, "simv_sha256": sha(build / "simv"),
                "points_sha256": sha(build / "points.xz"), "spike_sha256": sha(spike),
                "generator_revision": subprocess.check_output(
                    ["git", "-C", DIVEFUZZ, "rev-parse", "HEAD"], text=True).strip(),
                "compiler_version": subprocess.check_output(
                    ["riscv64-unknown-elf-gcc", "-dumpfullversion"], text=True).strip()}
    manifest = run / "campaign.json"
    if manifest.exists():
        existing = receipt.read(manifest)
        if any(existing.get(key) != value for key, value in identity.items()):
            raise ValueError(f"Campaign configuration changed: {manifest}")
    else:
        layout.register(root, METHOD, build / "points.xz", run, dut)
        receipt.save(manifest, identity)
    completed = resume(run)
    pending = [seed for seed in seeds if seed not in completed]
    measurement = Measurement(run)
    if pending:
        receipt.resume_clock(run)
    for seed in pending[:limit]:
        target = run / "native" / f"seed-{seed}"
        target.mkdir(parents=True, exist_ok=True)
        attempt = target / "simulation"
        generated = target / "generated"
        if attempt.exists() or generated.exists():
            retry = target / f"retry-{time.time_ns()}"
            retry.mkdir()
            generated = retry / "generated"
            attempt = retry / "simulation"
        bits = 32 if dut == "VexRiscv" else 64
        template, payload = generate_payload(generated, bits, seed)
        try:
            count, vendor = run_dut(dut, build, attempt, template, payload, spike, env, seed,
                                    convergence=measurement)
            print(f"{dut} seed {seed}: PASS ({count} Spike matches, {vendor} vendor checks)", flush=True)
        except (ValueError, subprocess.SubprocessError) as error:
            timing = attempt / "vcs/simv.json"
            if not timing.is_file():
                raise
            print(f"{dut} seed {seed}: {error}", flush=True)
        archive_source(run, seed, attempt / "vcs")
        completed.add(seed)
    print(f"{dut}: {len(completed)}/{len(seeds)} measured stimuli", flush=True)
    return len(completed)


def summarize(root, duts, campaign, budget, thresholds):
    destination = root / "comparison-5000"
    destination.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("MPLCONFIGDIR", str(destination / "mpl"))
    from plot import plot_dut

    rows = []
    has_precov = all((root / "runs" / dut / "precov" / campaign / "layout.json").is_file() for dut in duts)
    methods = (*BASELINES, METHOD) if has_precov else ("morfuzz", "cascade", METHOD)
    for dut in duts:
        canonical = root / "coverage-layout" / dut / "points.xz"
        for method in methods:
            run = root / "runs" / dut / method / campaign
            rows.extend(report.accumulate(root, method, run, canonical, dut, require_workload=True))
        plot_dut(destination / "figures" / dut, dut, [row for row in rows if row["dut"] == dut])
    report.write_csv(destination / "coverage-prefix.csv", rows)
    if has_precov:
        report.write_csv(destination / "summary-four-methods.csv", report.summarize(rows, budget, thresholds))
    report.write_csv(destination / "summary-5000.csv", report.summarize(
        [row for row in rows if row["method"] != "precov"], budget, thresholds))


def main():
    parser = argparse.ArgumentParser(description="Run or resume the formal DiveFuzz convergence experiment")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--trace-builds", type=Path)
    parser.add_argument("--limit", type=int, help="maximum new seeds per DUT in this invocation")
    parser.add_argument("--dut", choices=DUTS, action="append")
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if not args.report_only and not SPIKE_ENGINE_AVAILABLE:
        parser.error("Spike engine is unavailable")
    if not args.report_only and args.trace_builds is None:
        parser.error("--trace-builds is required for simulation")
    root = args.root.resolve(strict=True)
    selected = tuple(dict.fromkeys(args.dut or DUTS))
    with (root / "experiment.toml").open("rb") as stream:
        profiles = tomllib.load(stream)
    config = profiles["formal_1000"]
    seeds = range(config["cascade_seed_first"], config["cascade_seed_last"] + 1)
    if len(seeds) != config["stimuli_per_method"]:
        parser.error("formal profile seed range and budget differ")
    campaign = f"seed-{config['campaign_seed']}"
    thresholds = profiles["four_dut_smoke"]["threshold_pct"]
    if args.report_only:
        for dut in DUTS:
            run = root / "runs" / dut / METHOD / campaign
            entries = [receipt.read(path) for path in (run / "attempts").glob("*.json")]
            measured = {entry["native_seed"] for entry in entries
                        if entry["status"] not in {"started", "interrupted", "instrumentation_failed"}
                        and (entry["simv_seconds"] is not None or entry["status"] == "timeout")}
            if measured != set(seeds):
                raise ValueError(f"{dut}: {len(measured)}/{len(seeds)} measured stimuli")
        summarize(root, DUTS, campaign, len(seeds), thresholds)
        return
    builds = args.trace_builds.resolve(strict=True)
    with ProcessPoolExecutor(max_workers=len(selected)) as pool:
        jobs = [pool.submit(run_campaign, root, dut, campaign, builds, seeds, args.limit,
                            config["simv_wall_seconds"]) for dut in selected]
        counts = [job.result() for job in jobs]
    if selected == DUTS and all(count == len(seeds) for count in counts):
        summarize(root, DUTS, campaign, len(seeds), thresholds)


if __name__ == "__main__":
    main()
