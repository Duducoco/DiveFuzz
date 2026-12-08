import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import random
import re
import subprocess
import tempfile

import numpy as np

from generator.core.generator.generate_instrs import generate_instructions
from generator.reg_analyzer.spike_session import SPIKE_ENGINE_AVAILABLE
from generator.reg_analyzer.stateful_xor_cache import StatefulXORCache


DIVEFUZZ = Path(__file__).resolve().parents[1]
WORKSPACE = DIVEFUZZ.parents[1]
RUNNERS = WORKSPACE / "dv/vcs"
DUTS = ("rocket", "c910", "e603", "VexRiscv")
BUILD_FILES = ("simv", "simv.daidir", "coverage.vdb", "points.xz", "build-ready")


OPCODES = ("addi", "andi", "ori", "xori", "add", "sub", "and", "or", "xor", "slt", "sltu")
MULTIPLY = ("mul", "mulhu", "div", "divu", "rem", "remu")
INSTRUCTION_COUNT = 24
SPIKE_BOOT_INSTRUCTIONS = 5
MORFUZZ_MONITORS = WORKSPACE / "baselines/MorFuzz/precov"
TRACE = re.compile(r"^PRECOV_RETIRE ([\da-f]+) ([\da-f]+) ([\da-f]+) ([\da-f]+)$", re.M | re.I)
COMMIT = re.compile(r"^core[ \t]+0:[ \t]+\d+[ \t]+(0x[\da-f]+)[ \t]+\((0x[\da-f]+)\)(?:[ \t]+x[ \t]*(\d+)[ \t]+(0x[\da-f]+))?[^\n]*$", re.M | re.I)
DISASSEMBLED = re.compile(r"^\s*[\da-f]+:\s+[\da-f]{4,8}\s+\S", re.M | re.I)


@dataclass
class IntegerTemplate:
    arch_bits: int
    initialization: str

    @property
    def isa(self):
        return "rv32im_zicsr_zifencei" if self.arch_bits == 32 else "rv64imafdc_zicsr_zifencei"

    def get_complete_template(self, instructions):
        return (".text\n.option norvc\n.globl _start, main\n_start:\n"
                f"{self.initialization}\nmain:\n{instructions}\n"
                ".data\n.balign 8\n.globl tohost, fromhost\ntohost: .dword 0\nfromhost: .dword 0\n")


def generate_payload(directory, arch_bits, seed):
    random.seed(seed)
    np.random.seed(seed)
    initialization = "\n".join(f"    li x{register}, {random.randint(-1024, 1023)}"
                               for register in range(1, 32))
    template = IntegerTemplate(arch_bits, initialization)
    directory.mkdir()
    cache = StatefulXORCache.create_for_workload(num_seeds=1, instrs_per_seed=INSTRUCTION_COUNT)
    cache.create()
    try:
        accepted, rejected = generate_instructions(
            INSTRUCTION_COUNT, 0, True, arch_bits == 32, None, "", str(directory),
            cache.get_state_for_worker(), "rkt", jump_enable=False,
            template=template, instruction_pool={"RV_I": OPCODES, "RV_M": MULTIPLY},
        )
    finally:
        cache.cleanup()
    if accepted != INSTRUCTION_COUNT:
        raise ValueError(f"RV{arch_bits}: only {accepted}/{INSTRUCTION_COUNT} instructions validated by Spike")
    code = (directory / "seeds_0_.S").read_text().split("\nmain:\n", 1)[1].split("\n.data\n", 1)[0]
    if not any(line.strip().split(maxsplit=1)[0] in MULTIPLY for line in code.splitlines() if line.strip()):
        raise ValueError(f"RV{arch_bits}: seed {seed} contains no M instructions")
    checked_code = []
    for line in code.splitlines():
        checked_code.append(line)
        fields = line.strip().split(maxsplit=1)
        if fields and fields[0] in MULTIPLY:
            destination = fields[1].split(",", 1)[0].strip()
            if destination not in ("zero", "x0"):
                checked_code.append(f"    xori {destination}, {destination}, 0")
    print(f"RV{arch_bits}: Spike validated {accepted} instructions ({rejected} exhausted retries)", flush=True)
    return template, "\n".join((initialization, *checked_code))


def run_command(command, directory, log, env, timeout=240):
    with log.open("w") as stream:
        subprocess.run(command, cwd=directory, stdout=stream, stderr=subprocess.STDOUT,
                       env=env, timeout=timeout, check=True)


def extension_probes(arch_bits, seed):
    operands = random.Random(seed)
    first, second = operands.sample(range(2, 32), 2)
    probes = {
        "zicsr": ("csrr t4, mhartid",),
        "zifencei": (f"li t4, {second}", "fence.i"),
    }
    if arch_bits == 64:
        probes.update({
            "a": ("lla t0, divefuzz_scratch", f"li t1, {first}", "sw t1, 0(t0)",
                  f"li t2, {second}", "amoadd.w t4, t2, (t0)"),
            "a_memory": ("lw t4, 0(t0)",),
            "f": ("li t0, 0x6000", "csrs mstatus, t0", f"li t1, {first}", f"li t2, {second}",
                  "fcvt.s.w ft0, t1", "fcvt.s.w ft1, t2", "fadd.s ft2, ft0, ft1, rne", "fmv.x.w t4, ft2"),
            "d": ("fcvt.d.w ft0, t1", "fcvt.d.w ft1, t2", "fmul.d ft2, ft0, ft1, rne", "fmv.x.d t4, ft2"),
            "c": (f"li t4, {first}", ".option push", ".option rvc", f"c.addi t4, {second}",
                  "c.nop", ".option pop"),
        })
    lines = ["precov_native_end:"]
    for name, instructions in probes.items():
        lines.extend(instructions)
        lines.extend((f"precov_check_{name}:", "addi t5, t4, 1"))
    return "\n".join(lines), tuple(probes)


def vendor_probes(dut, seed):
    rng = random.Random(seed)
    mask = (1 << 64) - 1
    data = ()
    probes = {}
    setup = ()
    if dut == "c910":
        word = rng.getrandbits(64)
        leading = 1 << rng.randrange(64)
        reversed_word = int.from_bytes(word.to_bytes(8, "little"), "big")
        setup = ("li t0, 0x408000", "csrs 0x7c0, t0")
        probes = {
            "thead_rev": ((f"li t0, {word:#x}", "rev t4, t0"), reversed_word),
            "thead_ff0": ((f"li t0, {mask ^ leading:#x}", "ff0 t4, t0"), 64 - leading.bit_length()),
            "thead_ff1": ((f"li t0, {leading:#x}", "ff1 t4, t0"), 64 - leading.bit_length()),
            "thead_ff0_all_ones": (("li t0, -1", "ff0 t4, t0"), 64),
            "thead_ff1_zero": (("ff1 t4, zero",), 64),
        }
    elif dut == "e603":
        first = rng.getrandbits(64)
        second = rng.getrandbits(64)
        words = (rng.randint(1, 0x7fffffff), -rng.randint(1, 0x7fffffff), rng.randint(1, 0x7fffffff))
        sentinel = rng.randint(1, 0x7fffffff)
        setup = ("li t0, 0x18000", "csrs mstatus, t0", f"li t0, {first:#x}", f"li t1, {second:#x}")
        probes = {
            "nice_add": ((".insn r 0x0b, 7, 0, t4, t0, t1",), first + second),
            "nice_pipeadd": ((".insn r 0x0b, 7, 3, t4, t0, t1",), first + second),
            "nice_setup": (("li t0, 2", ".insn r 0x0b, 2, 4, zero, t0, zero",
                            ".insn r 0x0b, 4, 5, t4, zero, zero"), 2),
            "nice_copy_0": (("lla t0, divefuzz_nice_source", "lla t1, divefuzz_nice_dest",
                             "fence iorw, iorw", ".insn r 0x0b, 2, 1, zero, t0, zero",
                             ".insn r 0x0b, 2, 2, zero, t1, zero", "fence iorw, iorw",
                             "lw t4, 0(t1)"), words[0]),
            "nice_copy_1": (("lw t4, 4(t1)",), words[1]),
            "nice_copy_2": (("lw t4, 8(t1)",), words[2]),
            "nice_copy_guard": (("lw t4, 12(t1)",), sentinel),
            "nice_clear_0": ((".insn r 0x0b, 0, 7, zero, zero, zero",
                              ".insn r 0x0b, 2, 2, zero, t1, zero", "fence iorw, iorw",
                              "lw t4, 0(t1)"), 0),
            "nice_clear_1": (("lw t4, 4(t1)",), 0),
            "nice_clear_2": (("lw t4, 8(t1)",), 0),
            "nice_clear_guard": (("lw t4, 12(t1)",), sentinel),
            "nice_rowsum": ((".insn r 0x0b, 6, 6, t4, t0, zero",), sum(words) & 0xffffffff),
            "nice_column_0": ((".insn r 0x0b, 2, 2, zero, t1, zero", "fence iorw, iorw",
                               "lw t4, 0(t1)"), words[0]),
            "nice_column_1": (("lw t4, 4(t1)",), words[1]),
            "nice_column_2": (("lw t4, 8(t1)",), words[2]),
            "nice_column_guard": (("lw t4, 12(t1)",), sentinel),
        }
        data = (".balign 4", f"divefuzz_nice_source: .word {', '.join(map(str, words))}",
                f"divefuzz_nice_dest: .word -1, -1, -1, {sentinel}")

    lines = ["precov_vendor_begin:", *setup]
    expected = {}
    for name, (instructions, value) in probes.items():
        lines.extend(instructions)
        lines.extend((f"precov_check_{name}:", "addi t5, t4, 1"))
        expected[name] = (value + 1) & mask
    return "\n".join(lines), "\n".join(data), expected


def compare_vendor_checks(vcs_log, symbols, expected):
    checks = {symbols[f"precov_check_{name}"]: (name, value) for name, value in expected.items()}
    seen = set()
    for fields in TRACE.findall(vcs_log.read_text()):
        pc, instruction, destination, value = (int(field, 16) for field in fields)
        if pc not in checks:
            continue
        name, wanted = checks[pc]
        if pc in seen or (instruction, destination, value) != (0x001e8f13, 30, wanted):
            raise ValueError(f"{name}: expected one x30 write of {wanted:#x}, got x{destination}={value:#x}")
        seen.add(pc)
    missing = [name for pc, (name, _) in checks.items() if pc not in seen]
    if missing:
        raise ValueError(f"missing VCS vendor checkpoints: {', '.join(missing)}")
    return len(seen)


def compare_traces(vcs_log, spike_log, begin, end, offset, arch_bits, checkpoints, dut):
    mask = (1 << arch_bits) - 1

    def is_multiply_divide(insn):
        return insn & 0xfe00007f == 0x02000033

    def record(pc, insn, rd, value):
        if is_multiply_divide(insn):
            return pc, insn, 0, 0
        return pc, insn, rd, value & mask if rd else 0

    observed = []
    for fields in TRACE.findall(vcs_log.read_text()):
        pc, insn, rd, value = (int(field, 16) for field in fields)
        if begin <= pc < end or pc in checkpoints:
            observed.append(record(pc, insn, rd, value))
    expected = []
    for pc, insn, rd, value in COMMIT.findall(spike_log.read_text()):
        pc = int(pc, 16) - offset
        if begin <= pc < end or pc in checkpoints:
            expected.append(record(pc, int(insn, 16), int(rd or "0"), int(value or "0", 16)))
    count = (end - begin) // 4 + len(checkpoints)
    if len(expected) != count:
        raise ValueError(f"expected {count} records, got Spike={len(expected)}")
    if dut == "c910":
        observed = [entry for entry in observed if not is_multiply_divide(entry[1])]
        expected = [entry for entry in expected if not is_multiply_divide(entry[1])]
    for index, (actual, reference) in enumerate(zip(observed, expected)):
        if actual != reference:
            raise ValueError(f"retirement {index}: VCS {actual!r}, Spike {reference!r}")
    if len(observed) != len(expected):
        raise ValueError(f"expected {len(expected)} records, got VCS={len(observed)}")
    return len(expected)


def run_dut(dut, build, target, template, payload, spike, env, seed, *, convergence=None):
    target.mkdir(parents=True)
    adapter = "genfull" if dut == "VexRiscv" else dut
    wrapper = (MORFUZZ_MONITORS / f"{adapter}.S").read_text()
    source = target / "divefuzz.S"
    probes, names = extension_probes(template.arch_bits, seed)
    vendor, vendor_data, vendor_expected = vendor_probes(dut, seed)
    wrapper = wrapper.replace('    .include "payload.inc"', f"{payload}\n{probes}\n{vendor}")
    source.write_text(wrapper + f"\n.section .data\n.balign 4\ndivefuzz_scratch: .word 0\n{vendor_data}\n")
    output = target / "vcs"
    dut_env = env.copy()
    if dut == "rocket":
        dut_env.setdefault("ROCKET_TEST_ENV", str(WORKSPACE / "dv/out/builds/rocket/test-env"))
    if dut == "c910" and not Path(dut_env.get("TOOL_EXTENSION", "")).joinpath("riscv64-unknown-elf-gcc").is_file():
        dut_env.pop("TOOL_EXTENSION", None)
    measurement = convergence.start(output, seed) if convergence else None
    try:
        result = run_case(dut, build, target, template, spike, env, dut_env, source, output,
                          names, vendor_expected)
    except BaseException:
        if convergence:
            convergence.finish(measurement, output, "failed")
        raise
    if convergence:
        convergence.finish(measurement, output, "passed", output / "hits.bin")
    return result


def run_case(dut, build, target, template, spike, env, dut_env, source, output, names, vendor_expected):
    run_command(["bash", RUNNERS / dut / "run.sh", "run", build, "divefuzz", source, output],
                target, target / "vcs.log", dut_env)
    elf = output / "program.elf"
    symbols = {}
    for line in subprocess.check_output(["riscv64-unknown-elf-nm", "-P", elf], text=True).splitlines():
        fields = line.split()
        if fields[0].startswith("precov_"):
            symbols[fields[0]] = int(fields[2], 16)
    begin, end = symbols["precov_begin"], symbols["precov_vendor_begin"]
    checkpoints = {symbols[f"precov_check_{name}"] for name in names}
    disassembly = subprocess.check_output([
        "riscv64-unknown-elf-objdump", "-d", f"--start-address={begin}", f"--stop-address={end}", elf,
    ], text=True)
    instruction_count = len(DISASSEMBLED.findall(disassembly))
    offset = 0
    if dut == "c910":
        offset = 0x80000000
        reference_elf = target / "reference.elf"
        subprocess.run(["riscv64-unknown-elf-objcopy", f"--change-addresses={offset:#x}",
                        elf, reference_elf], check=True)
        elf = reference_elf
    memory = "0x60000000:0x100000,0x7ffff000:0x1000000"
    spike_log = target / "spike.log"
    run_command([spike, f"--isa={template.isa}", f"-m{memory}", f"--pc={begin + offset:#x}",
                 f"--instructions={SPIKE_BOOT_INSTRUCTIONS + instruction_count}", "--log-commits", elf],
                target, spike_log, env, timeout=30)
    vcs_log = output / "run.log"
    count = compare_traces(vcs_log, spike_log, begin, symbols["precov_native_end"],
                           offset, template.arch_bits, checkpoints, dut)
    vendor_count = compare_vendor_checks(vcs_log, symbols, vendor_expected) if vendor_expected else 0
    return count, vendor_count


def main():
    parser = argparse.ArgumentParser(description="Run DiveFuzz native Spike diversification and VCS differential tests")
    parser.add_argument("--trace-builds", required=True, type=Path,
                        help="MorFuzz co-simulation result directory with a retirement-enabled build for each DUT")
    parser.add_argument("--dut", choices=(*DUTS, "all"), default="all")
    parser.add_argument("--seed", type=int, action="append", metavar="UINT32")
    args = parser.parse_args()
    seeds = tuple(dict.fromkeys(args.seed or [1]))
    if any(not 0 <= seed < 2**32 for seed in seeds):
        parser.error("seed must be an unsigned 32-bit integer")
    build_root = args.trace_builds.resolve(strict=True)
    if not SPIKE_ENGINE_AVAILABLE:
        parser.error("build the native Spike Python extension before running")
    spike = DIVEFUZZ / "ref/riscv-isa-sim-adapter/build/spike"
    if not spike.is_file():
        parser.error(f"build the native Spike executable at {spike}")
    outputs = (DIVEFUZZ / "outputs").resolve()
    if not outputs.is_relative_to(DIVEFUZZ):
        parser.error("outputs must be inside DiveFuzz")
    outputs.mkdir(exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="precov-difftest-", dir=outputs))
    scratch = root / "tmp"
    scratch.mkdir()
    os.environ.update(TMPDIR=str(scratch), PYTHONDONTWRITEBYTECODE="1")
    os.chdir(root)
    env = dict(os.environ, PRECOV_CONVERGENCE="0", PRECOV_VCS_CAPTURE_CACHE="0",
               PRECOV_C910_MANAGED_TIMEOUT="0", C910_VCS_WALL_SECONDS="200")
    print(f"DiveFuzz differential outputs: {root}", flush=True)
    duts = DUTS if args.dut == "all" else (args.dut,)
    widths = {dut: 32 if dut == "VexRiscv" else 64 for dut in duts}
    passed = True
    builds = {}
    for dut in duts:
        build = root / "builds" / dut
        build.mkdir(parents=True)
        artifacts = build_root / dut / "build"
        subprocess.run(["cp", "-aL", "--reflink=auto", "--",
                        *(artifacts / name for name in BUILD_FILES), build], check=True)
        builds[dut] = build
    for seed in seeds:
        seed_root = root / f"seed-{seed}"
        seed_root.mkdir()
        try:
            generated = {width: generate_payload(seed_root / f"rv{width}", width, seed)
                         for width in sorted(set(widths.values()))}
        except (OSError, RuntimeError, ValueError) as error:
            print(f"seed {seed}: generation FAIL ({error})", flush=True)
            passed = False
            continue
        for dut in duts:
            try:
                count, vendor_count = run_dut(dut, builds[dut], seed_root / dut, *generated[widths[dut]],
                                              spike, env, seed)
                print(f"{dut} seed {seed}: PASS ({count} Spike matches, {vendor_count} vendor checks)", flush=True)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
                print(f"{dut} seed {seed}: FAIL ({error})", flush=True)
                passed = False
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
