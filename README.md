# DiveFuzz

DiveFuzz is a diversified instruction generation approach designed specifically for RISC-V CPUs. Its core idea is to drive testing through dynamically diversified instruction write-back values, enabling effective exploration of CPU states. More details can be found in the [paper](https://dl.acm.org/doi/10.1145/3719027.3765167). In addition, the project is under active development and will continue to incorporate new extensions and features.


## Get Start


Clone the main repository

```
git clone https://github.com/In2Sec/DiveFuzz
cd DiveFuzz
```

Clone the runtime-diversified version of riscv-isa-sim adapted for DiveFuzz as a `git submodule`

```
git submodule init ref/riscv-isa-sim-adapter
git submodule update ref/riscv-isa-sim-adapter
```

Navigate to the dut directory and select your target RISC-V CPU for testing. **If you already have the target existing, you can skip this step.**

```
cd dut

# Example: XiangShan
git submodule init XiangShan
```

## Requirements

### RISC-V toolchain

*DiveFuzz using RISC-V toolchain to generate test cases. For base usage, the following dependencies are required: `riscv64-unknown-elf-*`*

You can obtain the toolchain by following the instructions [here](https://github.com/riscv-collab/riscv-gnu-toolchain). We need the `newlib` version of the toolchain, which prefixes with `riscv64-unknown-elf-`, designed for embedded applications and bare metal development.

We recommend version 2025.11.27; Older versions may have issues with certain extensions not being supported.


### Spike RISC-V ISA simulator
*DiveFuzz's diverse test generation capability relies on the Spike RISC-V ISA simulator.*

The following dependencies are required to install Spike on Debian-based systems:

```
apt-get install device-tree-compiler libboost-regex-dev libboost-system-dev
```

Enter the submodule directory (`ref/riscv-isa-sim-adapter` and `ref/riscv-isa-sim`) to compile and install Spike.

```shell
cd ref/riscv-isa-sim-adapter # or cd ref/riscv-isa-sim
mkdir build
cd build
../configure
make
```

### Python libraries

*DiveFuzz requires the installation of Python, pip, and the necessary Python libraries.*

Assumes you have Python and pip installed, with a Python version **of** 3.10 **or newer**.Then install the necessary Python packages using pip:

```shell
cd DiveFuzz
pip install -r requirements.txt
```

Then, build the Spike C/C++ and python wrapper

```shell
cd ref/riscv-isa-sim-adapter/spike_engine
make
```

Finally, generate the instruction dictionary that the generator uses to encode instructions. Diversified generation (`dive_enable: true`) needs it:

```shell
# from the DiveFuzz root directory
git submodule update --init fuzzer/generator/reg_analyzer/riscv-opcodes
cd fuzzer/generator/reg_analyzer/riscv-opcodes
PYTHONPATH=src python -m riscv_opcodes -c 'rv*' 'unratified/rv*'   # writes instr_dict.json
```

## Environment Setup

### REF Configuration

To ensure that the system can locate the `spike` executable you just built, you need to add its path to your shell's `PATH` variable.

```shell
# make sure you are in the DiveFuzz root directory, then run:
export PATH="$(pwd)/ref/riscv-isa-sim-adapter/build:${PATH}"
```

**Important**: You need to re-run this command every time you open a new terminal session.

### DUT Configuration

Enter your DUT directory and build the emulator with:
```shell
export NOOP_HOME="$(pwd)"
make emu   
```



## Usage Example
This project is adapted for the **XiangShan** processor developed by the Beijing Institute of Open Source Chip (BOSC). The following examples are based on XiangShan; usage on other CPUs is similar.

`fuzzer/demo.yaml.dev` is the configuration file for DiveFuzz. You can modify it to fit your needs. Then rename it to `your_test.yaml` and place it in the `fuzzer` directory.

```yaml
# Device under test target config
dut_target:
# The name of the DUT target
- name: "XiangShan KMH DiveFuzz Inst 100"
  # How many threads to use
  threads: 16
  # The version of the DUT target
  version: commit:718a93f
  # Spike or NEMU or None
  diff_ref: Spike
  # The path of the DUT
  emu_path: /path/many_version/718a93f/XiangShan
  # Tell DiveFuzz how to run the DUT
  # notice: $1 is the input file
  cmd: ./build/emu -i $1  --diff /path/dut_fuzz/dut_instance/xs-env/XiangShan/ready-to-run/riscv64-spike-so

seeds:
- name: divefuzz_ins_10
  # Type of input for the seed. Allowed values: dir (directory input), divefuzz (DiveFuzz-formatted input), or leave unset for a single test case.
  input: divefuzz
  divefuzz:
    # TODO: Only generate seeds, do not deliver to DUT
    # gen_only: false
    # parallelism
    threads: 128
    # Whether to enable error elimination
    dive_enable: true
    # Generate or mutate
    mode: generate
    # Path to store seeds after generation/mutation
    seeds_output: /path/seeds_output_inst_100

    # The following features are only effective when the mode is set to generate
    # Number of seeds to generate
    seeds_num: 4
    # Number of instructions for each seed
    ins_num: 100
    # Special instruction generation for cva6
    is_cva6: false
    # Special instruction generation for rv32
    is_rv32: false
    template_type: 'xiangshan'
    # # The following features are only effective when the mode is set to mutate
    # # In mutation mode, the path to the initial corpus
    # mutate_input: /path/seeds_output_inst_100
    # # Enable instruction expansion mutation
    # enable_extension: true
    # # Excluded instruction extensions
    # exclude_extension: ['zicsr']
- name: dir_seeds
  # directory input
  input: dir
  # filter seeds by file suffix
  suffix: elf
  # the path of the directory
  path: /path/riscv_a

- name: seed_0
  # the path of the single test case
  path: /path/riscv_b/seed_0.elf

```


When you are ready to run DiveFuzz, run the following command:

```shell
cd fuzzer/
python run_dut.py --config your_test.yaml
```


After the execution is complete, you can find the results in the `outputs` directory.

DiveFuzz implements a three-tier logging system
1. **DiveFuzz runtime logs**  
   Directly output during execution of `run_dut.py`
   
2. **Seed configuration logs**  
   Stored at: `outputs/{configuration_file}-{seed_profile_name}.log`, like `outputs/your_test_divefuzz_ins_10.log`

3. **Per-seed execution logs**  
   Stored at: `outputs/{configuration_file}-{seed_profile_name}_{seed_basename}.log`, like `outputs/your_test-divefuzz_ins_10_seed_0_.elf.log`


## PreCov-Lab Spike differential tests

Follow the Spike adapter and instruction dictionary build steps above. After initializing the Spike adapter and before building `spike_engine`, apply the RV32 PC normalization patch on a clean checkout:

```sh
git -C ref/riscv-isa-sim-adapter apply "$PWD/precov-spike-rv32.patch"
```

From the DiveFuzz root, pass the top-level result directory of a completed MorFuzz `precov-cosim.sh` run. The differential runner reads the assembly wrappers and copies the retirement-enabled VCS builds into DiveFuzz before simulation.

```sh
python -B fuzzer/run_precov_difftest.py --trace-builds ../MorFuzz/build/<cosim-result> \
  --seed 3 --seed 4 --seed 5 --seed 6 --seed 7
```

For each seed and XLEN, DiveFuzz uses the checkpoint-based Spike validator and stateful XOR cache to generate 24 instructions from the I and M extensions. The differential test compares the retired PC, instruction encoding, and integer writeback values. A following integer instruction forwards each multiplication or division result to a writeback path visible in all four retirement monitors. The C910 monitor can omit the original multiply or divide retirement, so the C910 comparison uses the forwarded result.

Each seed also runs Zicsr and Zifencei probes. Rocket, C910, and E603 run A, F, D, and C probes with seeded operands. The probes compare the AMO return and memory results, single- and double-precision result bits, and compressed arithmetic result at labeled integer writebacks.

C910 also runs T-Head `rev`, `ff0`, and `ff1`. E603 exercises NICE addition, pipelined addition, configuration readback, row-buffer copy and clear, and row summation with column accumulation. The differential runner compares these vendor results against values computed in Python from each seed. Spike executes the standard ISA portion of the program. Use `--dut c910` or `--dut e603` with repeated `--seed` arguments to run an individual vendor profile.

Each invocation stages one VCS build per DUT and reuses it across seeds. The C910 reference ELF uses a relocated address range to match Spike's memory map. Generated assembly, VCS coverage, and Spike commit logs are stored under `outputs/precov-difftest-*/seed-*/`.

## PreCov-Lab coverage convergence

Run from the DiveFuzz root with Python 3.11 or newer, the differential-test dependencies, VCS, and an existing PreCov-Lab experiment containing the four DUT point tables and the PreCov, MorFuzz, and Cascade receipts for campaign seed 811.

```sh
python -B fuzzer/run_precov_convergence.py \
  --reference ../../dv/out/coverage/convergence/formal-5000-seed811-v2 \
  --seed 8 --seed 9 --seed 10
```

The runner builds VCS with the workspace retirement counters and the MorFuzz instruction trace bind. Provide `--trace-builds` to reuse an existing set of builds with both monitors, arranged as `<dut>/build/`. The Rocket build needs `SPIKE_ROOT` pointing to a Spike installation with FESVR headers and libraries. It defaults to the installation containing `spike` on `PATH`. Each run writes to a fresh directory under `outputs/`. Repeat `--dut` to select a subset, or omit it for all four DUTs.

The standard and vendor result checks run for each DiveFuzz stimulus. The shared convergence code validates the local build's point layout, then records VCS time, retired instructions, cycles, active wall time, and the coverage bitmap for each passed attempt. The report compares the selected seeds with the archived prefix of each other method at a common attempt budget. The experiment directory contains `tables/coverage-prefix.csv`, `tables/summary.csv`, and coverage curves under `figures/`.

### Formal 5,000-seed campaign

Use the formal experiment root and the dual-instrumented build directory from the convergence trial. The runner reads the seed range and timeout from the formal profile, runs the four DUTs in parallel, and preserves seed order within each DUT.

```sh
python -B fuzzer/run_precov_formal.py \
  --root ../../dv/out/coverage/convergence/formal-5000-seed811-v2 \
  --trace-builds outputs/<convergence-trial>/builds
```

Each DUT saves its source files, source hashes, VCS build and execution receipts in `runs/<dut>/divefuzz/seed-811/`. Rerunning the same command resumes from the archived receipts. `--limit` sets the number of new seeds per DUT for a bounded invocation. Once all four DUTs reach the configured budget, the runner writes `comparison-5000/coverage-prefix.csv`, `comparison-5000/summary-5000.csv`, and plots under `comparison-5000/figures/` at the experiment root. If PreCov results are available for all four DUTs, it also writes `comparison-5000/summary-four-methods.csv`.

### Rocket fast exit

Set `PRECOV_ROCKET_FAST_EXIT=1` when creating a fresh Rocket VCS build (via `dv/vcs/rocket/run.sh build`, `fuzzer/run_precov_convergence.py`, or `baselines/MorFuzz/scripts/precov-morfuzz.sh`) to pass `-DPRECOV_DTM_POLL_INTERVAL=256` natively during compilation and shorten the FESVR polling interval from 10,000 to 256 DMI no-ops without changing the `tohost` pass/fail check.

## Running the tests

```shell
pip install -r requirements-dev.txt
pytest
```

The tests check the instruction tables, mutate every instruction once, and generate, mutate and assemble seeds for each template. Assembly needs `riscv64-unknown-elf-as` on `PATH` (or `RISCV_AS=/path/to/as`); without it those checks are skipped. The diversified-generation test runs only when the Spike engine, `instr_dict.json`, `dtc` and the RISC-V binutils are all available. CI runs the same tests on every push.


## Affiliation

This project is developed by the Institute of Information Engineering, Chinese Academy of Sciences (CAS).

## Citation
```
@inproceedings{guo2025divefuzz,
  title={DiveFuzz: Enhancing CPU Fuzzing via Diverse Instruction Construction},
  author={Guo, Zihui and Yuan, Miaomiao and Yang, Yanqi and Chen, Liwei and Shi, Gang and Meng, Dan},
  booktitle={Proceedings of the 2025 ACM SIGSAC Conference on Computer and Communications Security},
  pages={1964--1978},
  year={2025}
}
```
