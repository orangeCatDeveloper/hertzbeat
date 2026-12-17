#!/usr/bin/env python3

# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Compare a baseline backend test run with a candidate run, both produced by run-variant.sh.

Usage: compare_runs.py BASELINE_DIR CANDIDATE_DIR
Exit status is 1 when any check reports FAIL.
"""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

# Test methods that need a running container; other methods in these classes pass without Docker.
MIGRATION_METHODS = (
    "upgradesUnscopedTokenRows",
    "keepsPreviouslyScopedRows",
    "upgradesDatabaseWhoseScheduleTableHibernateOwns",
    "upgradesDatabaseWhoseScheduleTableTheMigrationCreates",
)
DOCKER_METHODS = {
    "MysqlMigrationUpgradeTest": MIGRATION_METHODS,
    "PostgresqlMigrationUpgradeTest": MIGRATION_METHODS,
    "ChatMessageDaoPostgresqlTransactionTest": ("messageQueriesReadPostgresqlLobsOutsideCallerTransaction",),
    "MysqlR2dbcQueryExecutorIntegrationTest": (
        "shouldRunReadOnlyQueriesAcrossCompatibilityMatrix",
        "shouldReturnTimeoutErrorOnSlowQuery",
        "shouldSupportMysql8DefaultCachingSha2Users",
    ),
}
# Modules allowed to report only skipped testcases; empty until a real run shows one.
ALL_SKIPPED_ALLOWLIST: frozenset[str] = frozenset()
EXPECTED_GROUPS = {
    "baseline": {"baseline"},
    "split5": {"install", "G0", "G1", "G2", "G3", "G4"},
    "split2": {"install", "Ga", "Gb"},
    "concurrent": {"concurrent"},
    "concurrentpkg": {"concurrentpkg"},
}
CONCURRENT_VARIANTS = {"concurrent", "concurrentpkg"}
STEP_ONE_GROUP = "install"
# (upstream, downstream) module directories on the critical path.
DEPENDENT_PAIRS = (
    ("hertzbeat-common-core", "hertzbeat-common-spring"),
    ("hertzbeat-common-spring", "hertzbeat-warehouse"),
    ("hertzbeat-warehouse", "hertzbeat-alerter"),
    ("hertzbeat-alerter", "hertzbeat-manager"),
    ("hertzbeat-manager", "hertzbeat-ai-gateway"),
    ("hertzbeat-ai-gateway", "hertzbeat-startup"),
)
MOJO_LINE = re.compile(r"--- (\S+) \([^)]*\) @ (\S+) ---")
STAMP = re.compile(r"^(\d+) ", re.MULTILINE)
SUREFIRE_START = re.compile(r"--- surefire:\S*:test \([^)]*\) @ (\S+) ---")
CLASS_RESULT = re.compile(r"Tests run: .*(?:--|-) in (\S+)")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
JACOCO_ERRORS = re.compile(
    r"Unsupported class file major version|IllegalClassFormatException|Error while instrumenting"
    r"|Error while creating report|Cannot process instrumented class|JaCoCo agent.*(?:fail|error)",
    re.IGNORECASE)
JACOCO_VERSION = re.compile(r"jacoco(?:-maven-plugin)?:(\d+\.\d+\.\d+)")
BUILDER_LINE = re.compile(r"^\[(?:INFO|WARNING)\].*\bbuilder\b.*$", re.IGNORECASE | re.MULTILINE)


class Report:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.failed = False

    def fail(self, check: str, msg: str) -> None:
        self.failed = True
        self.lines.append(f"FAIL [{check}] {msg}")

    def warn(self, check: str, msg: str) -> None:
        self.lines.append(f"WARN [{check}] {msg}")

    def info(self, check: str, msg: str) -> None:
        self.lines.append(f"INFO [{check}] {msg}")


def read_lines(path: Path) -> list[str]:
    return [line for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def status_of(case: ET.Element) -> str:
    for tag, status in (("failure", "fail"), ("error", "error"), ("skipped", "skipped")):
        if case.find(tag) is not None:
            return status
    return "pass"


class Run:
    def __init__(self, root: Path, side: str, report: Report):
        self.root, self.side = root, side
        self.variant = (read_lines(root / "variant.txt") or ["?"])[0]
        self.complete = (root / "collection-complete").exists()
        self.stamped = {p.stem: ANSI.sub("", p.read_text(errors="replace"))
                        for p in sorted((root / "logs").glob("*.log"))}
        self.logs = {name: STAMP.sub("", text) for name, text in self.stamped.items()}
        self.test_outputs: dict[str, str] = {}
        self.modules_with_tests = read_lines(root / "modules-with-tests.txt")
        self.cases: Counter = Counter()
        self.classpath_values: dict[str, set[str]] = {}
        self.xml_modules: set[str] = set()
        self.class_module: dict[str, str] = {}
        surefire = root / "surefire"
        for output in sorted(surefire.rglob("*-output.txt")):
            self.test_outputs[output.relative_to(root).as_posix()] = output.read_text(errors="replace")
        for xml in sorted(surefire.rglob("TEST-*.xml")):
            module = xml.relative_to(surefire).as_posix().split("/target/surefire-reports/")[0]
            self.xml_modules.add(module)
            try:
                suite = ET.parse(xml).getroot()
            except ET.ParseError as e:
                report.fail("xml", f"{side}: cannot parse {xml.relative_to(root)}: {e}")
                continue
            props = {p.get("name"): p.get("value") for p in suite.iter("property")}
            value = props.get("surefire.test.class.path", props.get("java.class.path"))
            if value is None:
                report.fail("classpath", f"{side}: {xml.relative_to(root)} has no surefire.test.class.path "
                                         f"or java.class.path property")
            elif not [e for e in value.split(":") if e]:
                report.fail("classpath", f"{side}: {xml.relative_to(root)} has an empty classpath")
            else:
                self.classpath_values.setdefault(module, set()).add(value)
            streams = [el.text for el in suite.iter() if el.tag in ("system-out", "system-err") and el.text]
            if streams:
                self.test_outputs[xml.relative_to(root).as_posix()] = "\n".join(streams)
            for case in suite.iter("testcase"):
                classname = case.get("classname", "")
                self.class_module[classname] = module
                self.cases[(module, classname, case.get("name", ""), status_of(case))] += 1

    def surefire_windows(self) -> dict[str, tuple[int, int]]:
        """Per module: epoch second of the surefire:test mojo line and of its last per-class result line."""
        starts: dict[str, int] = {}
        ends: dict[str, int] = {}
        for text in self.stamped.values():
            for line in text.splitlines():
                m = STAMP.match(line)
                if not m:
                    continue
                stamp = int(m.group(1))
                start = SUREFIRE_START.search(line)
                if start:
                    artifact = start.group(1)
                    starts[artifact] = min(stamp, starts.get(artifact, stamp))
                result = CLASS_RESULT.search(line)
                if result and result.group(1) in self.class_module:
                    module = self.class_module[result.group(1)].rsplit("/", 1)[-1]
                    ends[module] = max(stamp, ends.get(module, stamp))
        return {m: (starts[m], ends[m]) for m in starts if m in ends}

    def group_logs(self) -> dict[str, str]:
        return {name: text for name, text in self.logs.items() if name != STEP_ONE_GROUP}


def reactor_build_order(text: str) -> list[str]:
    names, inside = [], False
    for line in text.splitlines():
        body = line.removeprefix("[INFO]").strip()
        if "Reactor Build Order:" in line:
            inside = True
            continue
        if inside:
            if not body:
                if names:
                    break
                continue
            names.append(re.sub(r"\s+\[\w+\]$", "", body).strip())
    return names


def built_artifacts(run: Run, name: str, text: str, report: Report) -> set[str]:
    artifacts = {artifact for _, artifact in MOJO_LINE.findall(text)}
    if not artifacts:
        report.fail("modules", f"{run.side}/{name}: no mojo execution lines in the log")
    order = reactor_build_order(text)
    if order and len(order) != len(artifacts):
        report.fail("modules", f"{run.side}/{name}: Reactor Build Order lists {len(order)} projects "
                               f"but mojos ran for {len(artifacts)}: {sorted(artifacts)}")
    return artifacts


def check_collection(b: Run, c: Run, report: Report) -> None:
    for run in (b, c):
        if not run.complete:
            report.fail("collection", f"{run.side}: collection-complete marker missing, artifact is incomplete")
        if run.variant not in EXPECTED_GROUPS:
            report.fail("collection", f"{run.side}: unknown variant {run.variant!r}")
    if b.variant != "baseline":
        report.fail("collection", f"baseline side is variant {b.variant!r}")
    if c.variant == "baseline":
        report.fail("collection", "candidate side is also variant 'baseline'")


def check_modules(b: Run, c: Run, report: Report) -> None:
    base_set: set[str] = set()
    for name, text in b.group_logs().items():
        base_set |= built_artifacts(b, name, text, report)
    if not base_set or len(base_set) < len(b.modules_with_tests):
        report.fail("modules", f"baseline built {len(base_set)} projects, fewer than "
                               f"{len(b.modules_with_tests)} modules with tests")
    groups = {name: built_artifacts(c, name, text, report) for name, text in c.group_logs().items()}
    union: set[str] = set()
    names = sorted(groups)
    for i, a in enumerate(names):
        for other in names[i + 1:]:
            overlap = groups[a] & groups[other]
            if overlap:
                report.fail("modules", f"groups {a} and {other} both built {sorted(overlap)}")
        union |= groups[a]
        report.info("modules", f"candidate group {a}: {len(groups[a])} projects {sorted(groups[a])}")
    if union != base_set:
        report.fail("modules", f"only in baseline: {sorted(base_set - union)}; only in candidate: {sorted(union - base_set)}")
    else:
        report.info("modules", f"union of candidate groups equals baseline ({len(base_set)} projects)")
    for run in (b, c):
        if not run.modules_with_tests:
            report.fail("modules", f"{run.side}: modules-with-tests.txt is missing or empty")
        for module in run.modules_with_tests:
            if module not in run.xml_modules:
                report.fail("modules", f"{run.side}: {module} has tests but no TEST-*.xml")
    if b.modules_with_tests != c.modules_with_tests:
        report.fail("modules", "modules-with-tests.txt differs between runs")


def check_tests_executed(b: Run, c: Run, report: Report) -> None:
    for run in (b, c):
        if sum(run.cases.values()) == 0:
            report.fail("executed", f"{run.side}: no testcases at all")
        executed = Counter()
        for (module, _, _, status), n in run.cases.items():
            if status != "skipped":
                executed[module] += n
        for module in run.modules_with_tests:
            if executed[module] == 0:
                if module in ALL_SKIPPED_ALLOWLIST:
                    report.info("executed", f"{run.side}: {module} has only skipped testcases (allowlisted)")
                else:
                    report.fail("executed", f"{run.side}: {module} has no executed (non-skipped) testcase")
        for cls, methods in DOCKER_METHODS.items():
            seen = Counter()
            for (_, classname, name, status), n in run.cases.items():
                if classname.rsplit(".", 1)[-1] == cls:
                    seen[(name, status)] += n
            for method in methods:
                statuses = Counter()
                for (name, status), n in seen.items():
                    if re.match(rf"{method}(?:\W|$)", name):
                        statuses[status] += n
                report.info("docker", f"{run.side} {cls}.{method}: {dict(sorted(statuses.items())) or 'no testcases'}")
                if sum(n for s, n in statuses.items() if s != "skipped") == 0:
                    report.fail("docker", f"{run.side}: {cls}.{method} has no executed testcase; experiment invalid "
                                          f"(testcases seen in class: {sorted(name for name, _ in seen) or 'none'})")
    if ALL_SKIPPED_ALLOWLIST:
        report.info("executed", f"all-skipped allowlist: {sorted(ALL_SKIPPED_ALLOWLIST)}")


def check_testcases(b: Run, c: Run, report: Report) -> None:
    for key, n in sorted((b.cases - c.cases).items()):
        report.fail("testcases", f"baseline has {n} more of {key}")
    for key, n in sorted((c.cases - b.cases).items()):
        report.fail("testcases", f"candidate has {n} more of {key}")
    for run in (b, c):
        statuses = Counter()
        for (_, _, _, status), n in run.cases.items():
            statuses[status] += n
        report.info("testcases", f"{run.side}: {sum(run.cases.values())} testcases {dict(sorted(statuses.items()))}")


def source_kind(entry: str) -> str | None:
    if "/project-local-repo/" in entry:
        return "project-local-repo"
    if "/.m2/repository/org/apache/hertzbeat/" in entry:
        return "m2"
    if re.search(r"/hertzbeat[^/]*/target/", entry):
        return "target"
    return None


def normalize_entry(entry: str) -> str:
    for pattern in (
        r".*/\.m2/repository/org/apache/hertzbeat/([^/]+)/[^/]+/([^/]+)$",
        r".*/project-local-repo/(?:[^/]+/)*?(hertzbeat[^/]*)/[^/]+/([^/]+)$",
    ):
        m = re.match(pattern, entry)
        if m:
            return f"hb:{m.group(1)}" + (":tests" if m.group(2).endswith("-tests.jar") else "")
    m = re.match(r".*/([^/]+)/target/(classes|test-classes|[^/]+\.jar)$", entry)
    if m and m.group(1).startswith("hertzbeat"):
        kind = m.group(2)
        if kind == "test-classes":
            return f"hb:{m.group(1)}:test-classes"
        return f"hb:{m.group(1)}" + (":tests" if kind.endswith("-tests.jar") else "")
    m = re.match(r".*/\.m2/repository/(.+)$", entry)
    if m:
        return f"m2:{m.group(1)}"
    return entry


def module_classpaths(run: Run, report: Report) -> dict[str, list[str]]:
    result = {}
    for module in sorted(run.xml_modules):
        values = run.classpath_values.get(module, set())
        if len(values) > 1:
            report.fail("classpath", f"{run.side}: {module} has {len(values)} distinct classpaths")
        if len(values) != 1:
            continue
        entries = [e for e in next(iter(values)).split(":") if e]
        kinds = Counter(k for k in map(source_kind, entries) if k)
        report.info("classpath-source", f"{run.side} {module}: {dict(sorted(kinds.items()))}")
        result[module] = [normalize_entry(e) for e in entries]
    return result


def check_classpaths(b: Run, c: Run, report: Report) -> None:
    bc, cc = module_classpaths(b, report), module_classpaths(c, report)
    for module in sorted(set(bc) | set(cc)):
        if module not in bc or module not in cc:
            report.fail("classpath", f"{module}: usable classpath only in {'baseline' if module in bc else 'candidate'}")
            continue
        if bc[module] == cc[module]:
            continue
        if Counter(bc[module]) != Counter(cc[module]):
            report.fail("classpath", f"{module}: only in baseline {sorted(set(bc[module]) - set(cc[module]))}; "
                                     f"only in candidate {sorted(set(cc[module]) - set(bc[module]))}")
        else:
            index = next(i for i, (x, y) in enumerate(zip(bc[module], cc[module])) if x != y)
            report.fail("classpath", f"{module}: same entries, order differs at {index}: "
                                     f"baseline {bc[module][index]} candidate {cc[module][index]}")
    if bc and bc.keys() == cc.keys() and all(bc[m] == cc[m] for m in bc):
        report.info("classpath", f"{len(bc)} modules have identical normalized classpaths")


def check_jacoco(b: Run, c: Run, report: Report) -> None:
    sizes = {}
    for run in (b, c):
        sizes[run.side] = {}
        for line in read_lines(run.root / "jacoco-sizes.txt"):
            size, module = line.split(maxsplit=1)
            sizes[run.side][module] = int(size)
        if not sizes[run.side]:
            report.fail("jacoco", f"{run.side}: jacoco-sizes.txt is missing or empty")
        if set(sizes[run.side]) != set(run.modules_with_tests):
            report.fail("jacoco", f"{run.side}: jacoco-sizes.txt modules {sorted(sizes[run.side])} differ from "
                                  f"modules-with-tests {sorted(run.modules_with_tests)}")
        versions = set()
        for name, text in run.logs.items():
            versions |= set(JACOCO_VERSION.findall(text))
        sources = {f"logs/{name}.log": text for name, text in run.logs.items()} | run.test_outputs
        for name, text in sorted(sources.items()):
            for line in text.splitlines():
                if JACOCO_ERRORS.search(line):
                    report.fail("jacoco", f"{run.side}/{name}: {line.strip()[:300]}")
        report.info("jacoco", f"{run.side}: jacoco plugin versions in logs {sorted(versions) or 'none found'}")
    for module in sorted(set(sizes["baseline"]) | set(sizes["candidate"])):
        sb, sc = sizes["baseline"].get(module, -1), sizes["candidate"].get(module, -1)
        if sb <= 0 or sc <= 0:
            report.fail("jacoco", f"{module}: jacoco.exec size baseline={sb} candidate={sc}")
    report.info("jacoco", "a non-empty jacoco.exec alone does not prove HertzBeat classes were instrumented")


def check_local_repo_unchanged(c: Run, report: Report) -> None:
    if c.variant not in ("split5", "split2"):
        return
    before, after = c.root / "jars-before.txt", c.root / "jars-after.txt"
    if not before.exists() or not after.exists():
        report.fail("local-repo", "candidate: jars-before.txt or jars-after.txt is missing")
        return
    old = {line.split(" ", 2)[2]: line for line in read_lines(before)}
    new = {line.split(" ", 2)[2]: line for line in read_lines(after)}
    if not old:
        report.fail("local-repo", "candidate: no HertzBeat jars in ~/.m2 before the concurrent step")
    changed = sorted(p for p in set(old) | set(new) if old.get(p) != new.get(p))
    for path in changed:
        report.fail("local-repo", f"~/.m2 HertzBeat artifact changed during the concurrent step: "
                                  f"{old.get(path)} -> {new.get(path)}")
    if old and not changed:
        report.info("local-repo", f"{len(old)} HertzBeat jars in ~/.m2 unchanged during the concurrent step")


def mojo_goals(run: Run) -> set[str]:
    goals = set()
    for name, text in run.group_logs().items():
        for mojo, _ in MOJO_LINE.findall(text):
            parts = mojo.split(":")
            goals.add(f"{parts[0]}:{parts[-1]}" if len(parts) >= 3 else mojo)
    return goals


def check_goals(b: Run, c: Run, report: Report) -> None:
    gb, gc = mojo_goals(b), mojo_goals(c)
    report.info("goals", f"only in baseline: {sorted(gb - gc)}; only in candidate: {sorted(gc - gb)}")


def dependent_overlaps(run: Run) -> list[str]:
    windows = run.surefire_windows()
    found = []
    for up, down in DEPENDENT_PAIRS:
        if up in windows and down in windows and windows[down][0] < windows[up][1]:
            found.append(f"{down} surefire started {windows[up][1] - windows[down][0]}s before {up} tests ended")
    return found


def timing(run: Run, report: Report) -> None:
    rows = [line.split("\t") for line in read_lines(run.root / "timing.tsv")]
    names = Counter(row[0] for row in rows)
    expected = EXPECTED_GROUPS.get(run.variant, set())
    for name in sorted(expected - set(names)):
        report.fail("timing", f"{run.side}: group {name} has no timing row")
    for name in sorted(set(names) - expected):
        report.fail("timing", f"{run.side}: unexpected group {name} for variant {run.variant}")
    for name, n in sorted(names.items()):
        if n != 1:
            report.fail("timing", f"{run.side}: group {name} has {n} timing rows")
    if set(run.logs) != expected:
        report.fail("timing", f"{run.side}: log files {sorted(run.logs)} do not match groups {sorted(expected)}")
    if not rows:
        return
    for name, start, end, rc in rows:
        report.info("timing", f"{run.side} {name}: {float(end) - float(start):.0f}s exit {rc}")
        if rc != "0":
            report.fail("timing", f"{run.side} group {name} exited {rc}")
    wall = max(float(r[2]) for r in rows) - min(float(r[1]) for r in rows)
    report.info("timing", f"{run.side} wall clock {wall:.0f}s ({wall / 60:.1f} min)")
    env = read_lines(run.root / "env.txt")
    cpu = next((line.split(":", 1)[1].strip() for line in env if line.startswith("Model name")), "unknown")
    report.info("env", f"{run.side}: nproc={env[0] if env else '?'} cpu={cpu}")
    mem = [int(line.split()[1]) for line in read_lines(run.root / "mem-used-mb.txt") if len(line.split()) == 2]
    report.info("env", f"{run.side}: peak used memory {max(mem) if mem else '?'} MB over {len(mem)} samples")


def check_builder(b: Run, c: Run, report: Report) -> None:
    report.info("builder", f"baseline dependent-module test overlaps: {dependent_overlaps(b) or 'none'}")
    if c.variant not in CONCURRENT_VARIANTS:
        return
    lines = sorted({m.group(0).strip()[:200] for text in c.logs.values() for m in BUILDER_LINE.finditer(text)})
    overlaps = dependent_overlaps(c)
    for line in lines:
        report.info("builder", f"candidate builder log line: {line}")
    for overlap in overlaps:
        report.info("builder", f"candidate: {overlap}")
    if overlaps:
        report.info("builder", "concurrent builder evidence: yes")
    else:
        report.warn("builder", "concurrent builder evidence: no; candidate timing does not count toward any "
                               "speed conclusion about the concurrent builder")


def compare(base: Path, cand: Path) -> Report:
    report = Report()
    b, c = Run(base, "baseline", report), Run(cand, "candidate", report)
    check_collection(b, c, report)
    check_modules(b, c, report)
    check_tests_executed(b, c, report)
    check_testcases(b, c, report)
    check_classpaths(b, c, report)
    check_jacoco(b, c, report)
    check_local_repo_unchanged(c, report)
    check_goals(b, c, report)
    check_builder(b, c, report)
    timing(b, report)
    timing(c, report)
    return report


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    report = Report()
    try:
        report = compare(Path(sys.argv[1]), Path(sys.argv[2]))
    except Exception as e:  # noqa: BLE001
        report.fail("internal", f"{type(e).__name__}: {e}")
    print("\n".join(report.lines))
    print("RESULT:", "FAIL" if report.failed else "PASS")
    return 1 if report.failed else 0


if __name__ == "__main__":
    sys.exit(main())
