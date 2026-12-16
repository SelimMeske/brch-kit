# K2/KSP build-time lab kit

Scripts for the master's thesis *Measuring and Explaining the Build-Time Effects of the Kotlin K2
Compiler and Kotlin Symbol Processing: An Empirical Study of Open-Source Android Projects*.

The kit prepares the eight projects in every variant (K2, K1, kapt, KSP), measures them with
Gradle Profiler under the protocol of the proposal, turns the raw output into tables, and runs
the analysis for RQ1 to RQ4. It is also the replication package of the study.

## Quick start

On a fresh Ubuntu server:

```bash
bash setup/setup_ubuntu.sh     # tools, JDK 21, Android SDK, analysis packages; ends with ./lab init
tmux new -s lab                # the long commands should survive a dropped SSH connection
./lab pilot                    # verify every build configuration, write the pilot report
./lab run                      # all measurement sessions; safe to interrupt and start again
./lab collect                  # raw output -> data/tidy/*.csv
./lab analyze                  # tables, figures, data/results/summary.md
```

Try the whole pipeline first without any Android tools (about 20 seconds):

```bash
./lab selftest
```

## Commands

| Command | What it does |
| --- | --- |
| `./lab init --machine server` | Stores the machine name (`server`, `laptop` or `ci`), JDK and Android SDK paths; downloads Gradle Profiler 0.26.0 and checks its checksum |
| `./lab doctor` | Checks tools, disk space, and whether the machine is quiet |
| `./lab prepare [project...]` | Clones the projects and creates one working copy per build configuration |
| `./lab pilot [project...]` | Verification build of every configuration, short smoke test of every scenario, pilot report. `--variance` adds full-length repeated blocks; `--redo` repeats builds that already passed |
| `./lab find-commit <project> [--apply]` | Finds the newest commit that K1 can still build (binary search over the history) |
| `./lab pick-file <project> [--use N]` | Lists widely used Kotlin files for the incremental scenarios |
| `./lab estimate` | Expected duration of the main run, from pilot timings |
| `./lab run [project...]` | Runs the sessions. Options: `--session N`, `--scenario clean`, `--comparison k1k2`, `--no-wait`, `--force`, `--max-blocks N` |
| `./lab status` | Progress, failed blocks, time left |
| `./lab import <folder>` | Merges raw results from another machine or from downloaded CI artifacts |
| `./lab collect` | Builds the tidy tables from everything under `data/raw` |
| `./lab analyze` | Statistics, figures and the summary |
| `./lab package [--with-raw]` | Zips scripts, configuration, tidy data and results |
| `./lab selftest` | Runs everything against simulated builds |

## Vocabulary

| Term | Meaning |
| --- | --- |
| cfg | One build configuration of a project, named `<compiler>-<tool>`: `k2-ksp`, `k1-ksp`, `k2-kapt`, `k2-none` |
| comparison | `k1k2` compares `k1-X` with `k2-X`; `kaptksp` compares `k2-kapt` with `k2-ksp`; `release` compares two Kotlin releases on two commits |
| scenario | `clean`, `abi`, `nonabi`, `uptodate`, and `clean_cold` (clean builds with cold daemons) |
| block | One Gradle Profiler run: warm-up builds, then measured builds, of one cfg and scenario |
| session | One randomized pass over all blocks of a machine |

## How a measurement runs

1. **Working copy.** Each cfg has its own git worktree at the pinned commit. Three kinds of
   changes can be applied, and the resulting diff is saved in `data/variant-patches/`:
   setup files (placeholders for private files), common changes (small K1-compatibility
   patches, applied to every cfg of the project), and the kapt/KSP conversion (only for the
   cfg whose tool differs from the project's own).
2. **Compiler.** Every build of the study runs with `gradle/lab.init.gradle`.
   With `-Plab.compiler=k1` it sets language and API version 1.9 on all Kotlin compile tasks,
   which selects the previous compiler; with `k2` it leaves the language version alone. In
   both variants it switches "all warnings as errors" off. Nothing in the project's build
   files is edited for this.
3. **Block.** Before a block, leftover daemons are stopped and the working copy is checked
   against its saved diff. Gradle Profiler then runs the warm-up and measured builds with
   `--no-build-cache --no-configuration-cache --offline` and writes one Kotlin build report
   (JSON) per build.
4. **Order.** Within a session the project and scenario cells are shuffled, and inside a cell
   the cfgs are shuffled, so the blocks of compared variants run next to each other in random
   order. The seed is fixed in `config/protocol.json`, so schedules are reproducible.
5. **Check.** `./lab collect` reads the language version of every compile task from the build
   reports. A build whose compile tasks ran with the wrong compiler is an error in `qa.csv`.

## Configuration

| File | Content |
| --- | --- |
| `config/protocol.json` | Sessions, warm-ups, measured builds per block, scenarios, cold series, Gradle arguments, Gradle Profiler version |
| `config/machines.json` | Which projects run on which machine; whether leftover daemons may be killed |
| `config/projects.json` | Per project: repository, commit, build task, own annotation-processing tool, comparisons, setup files, common patch, conversion edits, file for the incremental scenarios |
| `config/overrides.json` | Written by `find-commit --apply` and `pick-file --use`: commits and files that differ from `projects.json`. Commit this file |
| `config/phase_map.csv` | Maps the Kotlin plugin's metric names to the five compiler phases |
| `config/local.json` | This machine's name and tool paths (not shared) |

A project can use an earlier commit for the K1-K2 comparison only (`k1k2_commit`); settings
that differ at that commit go into `by_commit`. `find-commit --apply` writes both.

### Conversion edits

A conversion is a list of regular-expression edits with the expected number of matches.
If a build file has changed and an edit no longer matches, preparation stops with a clear
message instead of producing a half-converted project.

## Data

```
data/raw/<machine>/session-NN/
    schedule-*.json            the randomized order
    session.json               machine description, start time
    blocks/<nnnn>-<project>-<cfg>-<scenario>/
        block.json             status, timings, machine state before and after
        scenario.scenarios     the Gradle Profiler scenario that ran
        profiler.log           console output
        profile-out/           benchmark.csv, benchmark.json, profile.log (Gradle output)
        kotlin-reports/        one JSON build report per Gradle invocation (gzip)
data/pilot/<machine>/          verification builds, smoke blocks, pilot_report.md
data/tidy/                     blocks.csv builds.csv tasks.csv comparisons.csv modules.csv qa.csv
data/results/                  summary.md, tables/*.csv, figures/*.png and *.pdf
data/variant-patches/          the exact diff of every working copy
```

`builds.csv` has one row per build. `total_ms` is Gradle Profiler's wall-clock time. The
columns from the build report (`kotlin_compile_ms`, `processing_ms`, the phase columns) are
sums over tasks, so they add up across tasks that ran in parallel.

## Laptop and GitHub-hosted runner

Laptop: `bash setup/setup_macos.sh`, then `./lab pilot` once and `./lab run` (one session per
night). Copy `data/raw/laptop` to the machine where you analyse, or use `./lab import`.

GitHub-hosted runner: put the kit in a GitHub repository, copy `ci/measure.yml` to
`.github/workflows/measure.yml`, and start the workflow by hand once per day with session 1, 2
and 3. Then:

```bash
gh run download <run-id> --dir ci-artifacts     # repeat for each of the three runs
./lab import ci-artifacts
./lab collect && ./lab analyze
```

## Analysis

`./lab analyze` needs the packages in `analysis/requirements.txt` (the setup scripts install
them into `work/venv`). It writes:

| File | Content |
| --- | --- |
| `tables/rq1_k1_k2.csv` | K2/K1 ratio of total build time and Kotlin compilation time per project, scenario and machine, with bootstrap interval, Mann-Whitney test (Benjamini-Hochberg adjusted) and effect size |
| `tables/rq1_two_release_design.csv` | AnkiDroid with Kotlin 1.9.24 against 2.0.0, the design of the vendor benchmark |
| `tables/rq2_kapt_ksp.csv` | The same for KSP/kapt: total, annotation-processing, Kotlin and Java compilation time |
| `tables/rq3_phases.csv` | Compiler phases of clean builds, K1 against K2, and each phase's share of the gain |
| `tables/rq3_amdahl.csv` | Change predicted from the changed part's share of the build against the observed change |
| `tables/rq3_modules.csv`, `rq3_module_model.csv` | Per-module ratios with module characteristics, and the model that relates them |
| `tables/rq3_module_times_long.csv` | Input for `analysis/rq3_mixed_models.R` (lme4) |
| `tables/rq4_variation.csv` | Coefficient of variation and interquartile range per cfg, scenario and machine |
| `tables/rq4_machines.csv` | Effect per machine, agreement of direction, overlap of intervals |
| `tables/rq4_cold_warm.csv` | Effect with cold and with warm daemons |
| `figures/` | Eight figures, PNG (300 dpi) and PDF |
| `summary.md` | The main tables for the primary machine and one descriptive line per hypothesis |

The mixed model of the proposal (lme4) is in R:

```bash
Rscript analysis/rq3_mixed_models.R data/results
```

## When something fails

| Symptom | What to do |
| --- | --- |
| A verification build fails | Open `data/pilot/<machine>/pilot_report.md`. It lists Kotlin errors and Gradle's message. The full log is next to `verify.json` |
| K1 fails with a few Kotlin errors | Either a small patch (send the pilot report) or `./lab find-commit <project> --apply` |
| "expected N match(es) ... found M" during prepare | The project's build files differ from what the conversion was written for (other commit). The conversion edits in `config/projects.json` need an update |
| "The file for the incremental scenarios does not exist" | `./lab pick-file <project> --use 1` |
| A block fails during `./lab run` | It is retried once automatically. `./lab status` lists blocks that failed twice; `./lab run` again retries them. The evidence is in `failed-attempt-N/` |
| `./lab run` refuses to start on the laptop | Close Android Studio and emulators, or pass `--force` |
| Disk is full | Delete `work/wc/<project>/*/build` folders of finished projects, or `work/gradle-user-home/caches/build-cache-*` |
| `qa.csv` has "wrong language version" | The compiler switch did not reach those tasks. Do not use the data of that project; send `pilot_report.md` and one `profile-out/profile.log` |

## What was tested, and how

Tested where the kit was written (no Android SDK and no access to Maven repositories there):

- The complete pipeline against simulated builds (`./lab selftest`, 56 checks): preparation,
  patches, conversions, verification, commit search, smoke test, sessions with an injected
  failure, resume, two machines, collection, analysis. The analysis recovers the effects that
  the simulation puts in.
- The real Gradle Profiler 0.26.0 with a real Gradle (8.14.3) on a stand-in project: scenario
  files, all five scenarios, cold daemons, source-file changes, resume.
- The init script on real Gradle with stand-in compile tasks: language version 1.9 is set on
  all tasks, including tasks created late, and wins over a value the project sets itself.
- All 24 working copies were prepared from the real repositories at the pinned commits. Every
  conversion edit matched the expected number of places and every patch applied.
- The build-report parser was written against the Kotlin Gradle plugin sources of 2.0.0,
  2.1.21, 2.2.10, 2.3.0, 2.3.10 and 2.3.21, including the changed JSON layout of 2.3.20+.

Not tested, because it needs real Android builds: whether each project builds in each variant.
The second pilot round (`./lab pilot`) is that test. In particular the six kapt/KSP conversions
and the K1-compatibility patches are drafts written from reading the build files and the error
messages of the first pilot. `analysis/rq3_mixed_models.R` has not been run (no R available).

## Changes after the first run of `./lab pilot` on the server (16 December 2026)

The first real run built 11 of 24 configurations. These fixes came out of its report:

- Init script: the kapt stub task is no longer given the extra compiler argument. The Kotlin
  Gradle plugin clears that task's argument list, and adding to it failed the build (Kickstarter
  with K1). Reproduced and checked with a stand-in task on real Gradle.
- Pilot check: a module without Kotlin sources has a compile task with no language version;
  it no longer counts as "wrong compiler" (Pocket Casts).
- A working copy is rebuilt when its definition changes (config/projects.json, a patch or an
  overlay file). Before, a changed conversion needed `./lab prepare --force` to take effect.
- A stored verification result counts only for the exact definition, init script and Gradle
  arguments it was built with. Every measurement block records a fingerprint of the code and of
  the init script, and `./lab collect` reports blocks of one configuration that differ.
- The compiler check now covers the kapt stub task: with K1 it must run at language version
  1.9 as well. The pilot report shows the stub task's language version.
- A failed `git clone` is tried again. A conversion may also carry a patch file (`convert.patch`).
- `./lab selftest` uses the Python in `work/venv` when it exists, so it covers the analysis.
- Projects: the Android plugin's kapt is declared with a version (four projects); Tusky trusts
  the kapt-only artifacts in its dependency verification; AnkiDroid's git-hook task is excluded;
  the two AnkiDroid commits of 2024 lose a publishing plugin whose dependency is gone;
  Wikipedia's K1 patch has a second line.

None of the project fixes has been built yet; the next pilot run is their test.

## Licence note

The kit's own files are yours to use and publish with the thesis. `overlays/kickstarter/`
contains a corrected copy of a placeholder file from the Kickstarter repository (Apache 2.0).
The `patches/` are diffs against the projects' sources under their respective licences.
