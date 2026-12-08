import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib

from run_precov_difftest import (
    BUILD_FILES,
    DIVEFUZZ,
    DUTS,
    MORFUZZ_MONITORS,
    RUNNERS,
    SPIKE_ENGINE_AVAILABLE,
    WORKSPACE,
    generate_payload,
    run_command,
    run_dut,
)


sys.path.insert(0, str(WORKSPACE / "dv/convergence"))
import layout
import receipt
import report


METHOD = "divefuzz"
BASELINES = ("precov", "morfuzz", "cascade")


class Measurement:
    def __init__(self, run):
        self.run = run

    def start(self, output, seed):
        return receipt.start(self.run, output, f"seed-{seed}", seed)

    def finish(self, path, output, status, bitmap=None):
        result = receipt.finish(path, output, status, bitmap)
        if result == "instrumentation_failed":
            raise RuntimeError(f"Missing VCS timing or retirement counts in {output}")


def build_vcs(dut, directory, env):
    if not shutil.which("vcs"):
        raise ValueError("vcs is missing from PATH")
    directory.mkdir(parents=True)
    trace = "genfull" if dut == "VexRiscv" else dut
    for name in ("monitor", trace):
        source = MORFUZZ_MONITORS / f"{name}.sv"
        content = (Path(__file__).with_name("c910_retirement_monitor.sv").read_text()
                   if dut == "c910" and name == "monitor"
                   else "// VCS coverage exclude_file\n" + source.read_text())
        (directory / source.name).write_text(content)
    local = dict(env, PRECOV_EXTRA_VCS_FILES=f"{directory / 'monitor.sv'} {directory / f'{trace}.sv'}")
    if dut == "rocket":
        local.setdefault("ROCKET_VCS_RTL", str(WORKSPACE / "dv/out/builds/rocket/rtl"))
        spike = shutil.which("spike")
        if spike:
            local.setdefault("SPIKE_ROOT", str(Path(spike).resolve().parents[1]))
    if dut == "VexRiscv":
        local.setdefault("GENFULL_RTL", str(WORKSPACE / "dv/out/builds/VexRiscv/rtl/VexRiscv.v"))
    build = directory / "build"
    run_command(["bash", RUNNERS / dut / "run.sh", "build", build], directory,
                directory / "compile.log", local, timeout=900)
    return build


def stage_build(dut, directory, original, env):
    if original is None:
        build = build_vcs(dut, directory, env)
    else:
        build = directory / "build"
        build.mkdir(parents=True)
        source = original / dut / "build"
        artifacts = [source / name for name in BUILD_FILES if name != "points.xz" or (source / name).is_file()]
        subprocess.run(["cp", "-aL", "--reflink=auto", "--", *artifacts, build], check=True)
    if dut == "e603" and not (build / "points.xz").is_file():
        source = directory / "warmup.S"
        wrapper = (MORFUZZ_MONITORS / "e603.S").read_text()
        source.write_text(wrapper.replace('    .include "payload.inc"', "    nop"))
        run_command(["bash", RUNNERS / dut / "run.sh", "run", build, "warmup", source, directory / "warmup"],
                    directory, directory / "warmup.log", env)
    return build


def stage_reference(root, reference, dut, campaign, budget):
    paths = Path("coverage-layout") / dut
    (root / paths).mkdir(parents=True)
    shutil.copyfile(reference / paths / "points.xz", root / paths / "points.xz")
    for method in BASELINES:
        relative = Path("runs") / dut / method / campaign
        existing = reference / relative
        local = root / relative
        (local / "attempts").mkdir(parents=True)
        for name in ("layout.json", "workload.json"):
            (local / name).symlink_to(existing / name)
        points = Path(receipt.read(existing / "layout.json")["source_points"])
        if not (root / points).exists():
            (root / points).symlink_to(reference / points)
        stimuli = set()
        for attempt in sorted((existing / "attempts").glob("*.json")):
            entry = receipt.read(attempt)
            (local / "attempts" / attempt.name).symlink_to(attempt)
            if entry["bitmap"]:
                (local / entry["bitmap"]).symlink_to(existing / entry["bitmap"])
            if entry["status"] != "interrupted" and (entry["simv_seconds"] is not None or entry["status"] == "timeout"):
                stimuli.add(entry["stimulus"])
            if len(stimuli) == budget:
                break


def summarize(root, duts, campaign, budget, thresholds):
    os.environ.setdefault("MPLCONFIGDIR", str(root / "mpl"))
    import plot

    rows = []
    for dut in duts:
        canonical = root / "coverage-layout" / dut / "points.xz"
        for method in (*BASELINES, METHOD):
            directory = root / "runs" / dut / method / campaign
            measured = report.accumulate(root, method, directory, canonical, dut, require_workload=True)
            if not measured:
                raise ValueError(f"No measured attempts in {directory}")
            rows.extend(measured)
    tables = root / "tables"
    tables.mkdir()
    report.write_csv(tables / "coverage-prefix.csv", rows)
    report.write_csv(tables / "summary.csv", report.summarize(rows, budget, thresholds))
    for dut in duts:
        plot.plot_dut(root / "figures" / dut, dut, [row for row in rows if row["dut"] == dut])


def main():
    parser = argparse.ArgumentParser(description="Run DiveFuzz in a four-method PreCov-Lab convergence experiment")
    parser.add_argument("--reference", required=True, type=Path)
    parser.add_argument("--trace-builds", type=Path, help="reuse dual-instrumented VCS builds")
    parser.add_argument("--dut", choices=DUTS, action="append")
    parser.add_argument("--seed", type=int, action="append", required=True)
    args = parser.parse_args()
    seeds = tuple(dict.fromkeys(args.seed))
    if any(not 0 <= seed < 2**32 for seed in seeds):
        parser.error("seed must be an unsigned 32-bit integer")
    if not SPIKE_ENGINE_AVAILABLE:
        parser.error("build the native Spike Python extension before running")
    reference = args.reference.resolve(strict=True)
    original = args.trace_builds.resolve(strict=True) if args.trace_builds else None
    with (reference / "experiment.toml").open("rb") as stream:
        profile = tomllib.load(stream)["four_dut_smoke"]
    campaign = f"seed-{profile['campaign_seed']}"
    duts = tuple(dict.fromkeys(args.dut or DUTS))
    spike = DIVEFUZZ / "ref/riscv-isa-sim-adapter/build/spike"
    if not spike.is_file():
        parser.error(f"missing Spike executable {spike}")
    outputs = (DIVEFUZZ / "outputs").resolve()
    if not outputs.is_relative_to(DIVEFUZZ):
        parser.error("outputs must be inside DiveFuzz")
    outputs.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="precov-convergence-", dir=outputs))
    scratch = root / "tmp"
    scratch.mkdir()
    os.environ.update(TMPDIR=str(scratch), PYTHONDONTWRITEBYTECODE="1")
    os.chdir(root)
    env = dict(os.environ, PRECOV_CONVERGENCE="1", PRECOV_C910_MANAGED_TIMEOUT="1",
               PRECOV_SIMV_WALL_SECONDS=str(profile["simv_wall_seconds"]))
    print(f"DiveFuzz convergence outputs: {root}", flush=True)
    passed = True
    for dut in duts:
        stage_reference(root, reference, dut, campaign, len(seeds))
        build = stage_build(dut, root / "builds" / dut, original, env)
        run = root / "runs" / dut / METHOD / campaign
        layout.register(root, METHOD, build / "points.xz", run, dut)
        receipt.clock(run)
        arch_bits = 32 if dut == "VexRiscv" else 64
        for seed in seeds:
            target = run / "native" / f"seed-{seed}"
            target.mkdir(parents=True)
            try:
                template, payload = generate_payload(target / "generated", arch_bits, seed)
                count, vendor = run_dut(dut, build, target / "simulation", template, payload, spike, env, seed,
                                        convergence=Measurement(run))
                print(f"{dut} seed {seed}: PASS ({count} Spike matches, {vendor} vendor checks)", flush=True)
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
                print(f"{dut} seed {seed}: FAIL ({error})", flush=True)
                passed = False
    summarize(root, duts, campaign, len(seeds), profile["threshold_pct"])
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
