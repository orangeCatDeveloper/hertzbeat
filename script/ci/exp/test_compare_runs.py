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

"""Synthetic baseline/split runs: one clean pair and one injected fault per check."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from compare_runs import compare  # noqa: E402

WS = "/home/runner/work/hertzbeat/hertzbeat"
M2 = "/home/runner/.m2/repository"
M2_HB = f"{M2}/org/apache/hertzbeat"
SPRING = f"{M2}/org/springframework/spring-core/6.2.0/spring-core-6.2.0.jar"
JUNIT = f"{M2}/org/junit/jupiter/junit-jupiter-api/5.11.0/junit-jupiter-api-5.11.0.jar"

CORE = "hertzbeat-common-core"
SPRING_MOD = "hertzbeat-common-spring"
ALERTER = "hertzbeat-alerter"
STARTUP = "hertzbeat-startup"
R2DBC = "hertzbeat-collector/hertzbeat-collector-mysql-r2dbc"
R2DBC_IT = "org.apache.hertzbeat.collector.mysql.r2dbc.MysqlR2dbcQueryExecutorIntegrationTest"
MIGRATION = "org.apache.hertzbeat.startup.migration"

MIGRATION_METHODS = ("upgradesUnscopedTokenRows", "keepsPreviouslyScopedRows",
                     "upgradesDatabaseWhoseScheduleTableHibernateOwns",
                     "upgradesDatabaseWhoseScheduleTableTheMigrationCreates")
CHAT_DAO = "org.apache.hertzbeat.startup.dao.ChatMessageDaoPostgresqlTransactionTest"
CASES = {
    CORE: [("org.apache.hertzbeat.common.UtilTest", "parses", "pass"),
           ("org.apache.hertzbeat.common.UtilTest", "rejects", "pass")],
    SPRING_MOD: [("org.apache.hertzbeat.common.spring.BeanTest", "loads", "pass")],
    ALERTER: [("org.apache.hertzbeat.alert.RuleTest", "fires", "pass"),
              ("org.apache.hertzbeat.alert.RuleTest", "slowPath", "skipped")],
    STARTUP: [*((f"{MIGRATION}.MysqlMigrationUpgradeTest", m, "pass") for m in MIGRATION_METHODS),
              *((f"{MIGRATION}.PostgresqlMigrationUpgradeTest", m, "pass") for m in MIGRATION_METHODS),
              (CHAT_DAO, "messageQueriesReadPostgresqlLobsOutsideCallerTransaction", "pass")],
    R2DBC: [(R2DBC_IT, "shouldRunReadOnlyQueriesAcrossCompatibilityMatrix()[1]", "pass"),
            (R2DBC_IT, "shouldRunReadOnlyQueriesAcrossCompatibilityMatrix()[2]", "pass"),
            (R2DBC_IT, "shouldRejectIllegalSqlBeforeConnecting", "pass"),
            (R2DBC_IT, "shouldReturnTimeoutErrorOnSlowQuery", "pass"),
            (R2DBC_IT, "shouldSupportMysql8DefaultCachingSha2Users", "pass"),
            ("org.apache.hertzbeat.collector.mysql.r2dbc.SqlGuardTest", "guards", "pass")],
}
# Module -> artifactId as printed in "@ artifactId ---" mojo lines.
ARTIFACT = {CORE: CORE, SPRING_MOD: SPRING_MOD, ALERTER: ALERTER, STARTUP: STARTUP,
            R2DBC: "hertzbeat-collector-mysql-r2dbc"}
T0 = 1797480000
# Module -> (epoch second surefire starts, epoch second its last test class finishes); sequential along the chain.
SEQUENTIAL = {CORE: (T0, T0 + 60), SPRING_MOD: (T0 + 70, T0 + 100), R2DBC: (T0, T0 + 50),
              ALERTER: (T0 + 110, T0 + 200), STARTUP: (T0 + 210, T0 + 300)}


def stamp(when: int, text: str) -> str:
    return "".join(f"{when} {line}\n" for line in text.splitlines())


def module_log(modules, windows, root: bool = False, reactor: bool = True) -> str:
    """Maven output with the epoch-second prefix that run-variant.sh adds to every line."""
    artifacts = (["hertzbeat"] if root else []) + [ARTIFACT[m] for m in modules]
    out = stamp(T0 - 30, reactor_order(*artifacts)) if reactor else ""
    if root:
        out += stamp(T0 - 20, "[INFO] --- jacoco:0.8.11:prepare-agent (prepare-agent) @ hertzbeat ---")
    for module in modules:
        start, end = windows[module]
        a = ARTIFACT[module]
        out += stamp(start - 5, f"[INFO] --- jacoco:0.8.11:prepare-agent (prepare-agent) @ {a} ---")
        out += stamp(start, f"[INFO] --- surefire:3.2.5:test (default-test) @ {a} ---")
        for cls in sorted({c[0] for c in CASES[module]}):
            out += stamp(end, f"[INFO] Tests run: 1, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: 0.1 s -- in {cls}")
    return out


def reactor_order(*names: str) -> str:
    body = "".join(f"[INFO] {n:<60} [jar]\n" for n in names)
    return f"[INFO] Reactor Build Order:\n[INFO]\n{body}[INFO]\n"


def testsuite(cases, classpath: list[str] | None, system_out: str = "") -> str:
    rows = []
    for cls, name, status in cases:
        inner = {"pass": "", "skipped": "<skipped/>", "fail": "<failure/>", "error": "<error/>"}[status]
        rows.append(f'<testcase classname="{cls}" name="{name}">{inner}</testcase>')
    props = "" if classpath is None else \
        f'<properties><property name="surefire.test.class.path" value="{":".join(classpath)}"/></properties>'
    out = f"<system-out>{system_out}</system-out>" if system_out else ""
    return f'<testsuite time="60">{props}{"".join(rows)}{out}</testsuite>'


class Run:
    def __init__(self, root: Path, variant: str, upstream: str):
        self.root = root
        self.variant = variant
        self.cases = {m: list(c) for m, c in CASES.items()}
        self.classpath = {}
        for module in self.cases:
            own = f"{WS}/{module}/target"
            deps = [] if module == CORE else [upstream.format(a=CORE), SPRING]
            self.classpath[module] = [f"{own}/test-classes", f"{own}/classes", *deps, JUNIT]
        self.logs: dict[str, str] = {}
        self.system_out: dict[str, str] = {}
        self.output_files: dict[str, str] = {}
        self.jacoco = {m: 4096 for m in self.cases}
        self.modules_with_tests = sorted(self.cases)
        self.timing = []
        self.jars_before = self.jars_after = None
        self.complete = True

    def write(self) -> Path:
        (self.root / "logs").mkdir(parents=True)
        (self.root / "variant.txt").write_text(self.variant + "\n")
        for name, text in self.logs.items():
            (self.root / "logs" / f"{name}.log").write_text(text)
        for module, cases in self.cases.items():
            by_class: dict[str, list] = {}
            for case in cases:
                by_class.setdefault(case[0], []).append(case)
            reports = self.root / "surefire" / module / "target" / "surefire-reports"
            reports.mkdir(parents=True)
            for cls, cls_cases in by_class.items():
                (reports / f"TEST-{cls}.xml").write_text(
                    testsuite(cls_cases, self.classpath[module], self.system_out.get(cls, "")))
        for rel, text in self.output_files.items():
            (self.root / "surefire" / rel).write_text(text)
        (self.root / "modules-with-tests.txt").write_text("\n".join(self.modules_with_tests) + "\n")
        (self.root / "jacoco-sizes.txt").write_text("".join(f"{s} {m}\n" for m, s in sorted(self.jacoco.items())))
        (self.root / "timing.tsv").write_text("".join("\t".join(map(str, row)) + "\n" for row in self.timing))
        (self.root / "env.txt").write_text("4\nModel name:   AMD EPYC 7763 64-Core Processor\n")
        (self.root / "mem-used-mb.txt").write_text("100 3000\n105 9100\n110 8000\n")
        if self.jars_before is not None:
            (self.root / "jars-before.txt").write_text(self.jars_before)
            (self.root / "jars-after.txt").write_text(self.jars_after)
        if self.complete:
            (self.root / "collection-complete").touch()
        return self.root


GROUP_A = (ALERTER, STARTUP)
GROUP_B = (CORE, SPRING_MOD, R2DBC)
JARS = "".join(f"1765958400.0 2048 {M2_HB}/{a}/2.0-SNAPSHOT/{a}-2.0-SNAPSHOT.jar\n"
               for a in sorted(ARTIFACT.values()))


def baseline(tmp: Path) -> Run:
    run = Run(tmp / "baseline", "baseline", WS + "/{a}/target/{a}-2.0-SNAPSHOT.jar")
    run.logs["baseline"] = module_log(GROUP_B + GROUP_A, SEQUENTIAL, root=True)
    run.timing = [("baseline", 0, 700, 0)]
    return run


def split2(tmp: Path) -> Run:
    run = Run(tmp / "split", "split2", M2_HB + "/{a}/2.0-SNAPSHOT/{a}-2.0-SNAPSHOT.jar")
    run.logs["install"] = module_log(GROUP_B + GROUP_A, SEQUENTIAL, root=True)
    run.logs["Gb"] = module_log(GROUP_B, SEQUENTIAL, root=True)
    run.logs["Ga"] = module_log(GROUP_A, SEQUENTIAL)
    run.timing = [("install", 0, 120, 0), ("Gb", 125, 300, 0), ("Ga", 125, 400, 0)]
    run.jars_before = run.jars_after = JARS
    return run


def concurrent(tmp: Path, overlap: bool = True) -> Run:
    run = Run(tmp / "concurrent", "concurrent", WS + "/{a}/target/{a}-2.0-SNAPSHOT.jar")
    windows = dict(SEQUENTIAL)
    if overlap:
        windows[SPRING_MOD] = (T0 + 30, T0 + 100)
    every = ["hertzbeat", *(ARTIFACT[m] for m in GROUP_B + GROUP_A)]
    run.logs["concurrent"] = module_log(GROUP_B + GROUP_A, windows, root=True) + \
        stamp(T0 + 400, "".join(f"[INFO] --- jacoco:0.8.11:report (report) @ {a} ---\n" for a in every))
    run.timing = [("concurrent", 0, 500, 0)]
    return run


class CompareRunsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.base = baseline(self.tmp)
        self.cand = split2(self.tmp)

    def run_compare(self):
        report = compare(self.base.write(), self.cand.write())
        return report, "\n".join(report.lines)

    def assert_fails(self, *expected: tuple[str, str]):
        report, text = self.run_compare()
        print(f"\n--- {self._testMethodName}\n" + "\n".join(line for line in report.lines if not line.startswith("INFO")))
        self.assertTrue(report.failed, text)
        for check, needle in expected:
            self.assertTrue(any(line.startswith(f"FAIL [{check}]") and needle in line for line in report.lines),
                            f"no FAIL [{check}] containing {needle!r}:\n{text}")

    def test_identical_runs_pass(self):
        report, text = self.run_compare()
        print(f"\n--- {self._testMethodName}\n{text}")
        self.assertFalse(report.failed, text)
        self.assertIn("INFO [docker] candidate MysqlR2dbcQueryExecutorIntegrationTest."
                      "shouldRunReadOnlyQueriesAcrossCompatibilityMatrix: {'pass': 2}", text)
        self.assertNotIn("shouldRejectIllegalSqlBeforeConnecting", text)
        self.assertIn("candidate wall clock 400s", text)
        self.assertIn("peak used memory 9100 MB", text)
        self.assertIn("INFO [classpath-source] candidate hertzbeat-alerter: {'m2': 1, 'target': 2}", text)
        self.assertIn("INFO [classpath-source] baseline hertzbeat-alerter: {'target': 3}", text)

    def test_concurrent_with_overlap_shows_evidence(self):
        self.cand = concurrent(self.tmp)
        report, text = self.run_compare()
        print(f"\n--- {self._testMethodName}\n" + "\n".join(
            line for line in report.lines if "[builder]" in line or "[goals]" in line))
        self.assertFalse(report.failed, text)
        self.assertIn("INFO [builder] concurrent builder evidence: yes", text)
        self.assertIn("only in candidate: ['jacoco:report']", text)

    def test_concurrent_without_overlap_warns(self):
        self.cand = concurrent(self.tmp, overlap=False)
        report, text = self.run_compare()
        print(f"\n--- {self._testMethodName}\n" + "\n".join(line for line in report.lines if "[builder]" in line))
        self.assertIn("WARN [builder] concurrent builder evidence: no", text)

    def test_missing_module(self):
        del self.cand.logs["Ga"]
        self.cand.timing.pop()
        del self.cand.cases[ALERTER]
        self.cand.jacoco[ALERTER] = -1
        self.assert_fails(("modules", "only in baseline: ['hertzbeat-alerter', 'hertzbeat-startup']"),
                          ("modules", "candidate: hertzbeat-alerter has tests but no TEST-*.xml"),
                          ("testcases", "'fires', 'pass'"),
                          ("timing", "candidate: group Ga has no timing row"),
                          ("jacoco", "hertzbeat-alerter"))

    def test_pass_becomes_skipped(self):
        case = CASES[CORE][0]
        self.cand.cases[CORE][0] = (case[0], case[1], "skipped")
        self.assert_fails(("testcases", "baseline has 1 more of ('hertzbeat-common-core', "
                                        "'org.apache.hertzbeat.common.UtilTest', 'parses', 'pass')"),
                          ("testcases", "candidate has 1 more of ('hertzbeat-common-core', "
                                        "'org.apache.hertzbeat.common.UtilTest', 'parses', 'skipped')"))

    def test_extra_testcase(self):
        self.cand.cases[ALERTER].append(("org.apache.hertzbeat.alert.RuleTest", "extra", "pass"))
        self.assert_fails(("testcases", "candidate has 1 more of ('hertzbeat-alerter', "
                                        "'org.apache.hertzbeat.alert.RuleTest', 'extra', 'pass')"))

    def test_classpath_entry_differs(self):
        self.cand.classpath[ALERTER][3] = f"{M2}/org/springframework/spring-core/6.1.0/spring-core-6.1.0.jar"
        self.assert_fails(("classpath", "hertzbeat-alerter: only in baseline ['m2:org/springframework/spring-core/6.2.0"))

    def test_classpath_order_differs(self):
        cp = self.cand.classpath[ALERTER]
        cp[3], cp[4] = cp[4], cp[3]
        self.assert_fails(("classpath", "hertzbeat-alerter: same entries, order differs at 3"))

    def test_missing_classpath_property(self):
        self.cand.classpath[ALERTER] = None
        self.base.classpath[ALERTER] = None
        self.assert_fails(("classpath", "candidate: surefire/hertzbeat-alerter/target/surefire-reports/"
                                        "TEST-org.apache.hertzbeat.alert.RuleTest.xml has no surefire.test.class.path"),
                          ("classpath", "baseline: surefire/hertzbeat-alerter"))

    def test_distinct_classpaths_in_one_module(self):
        self.cand.cases[ALERTER].append(("org.apache.hertzbeat.alert.OtherTest", "runs", "pass"))
        self.base.cases[ALERTER].append(("org.apache.hertzbeat.alert.OtherTest", "runs", "pass"))
        self.cand.write()
        other = self.cand.root / "surefire" / ALERTER / "target" / "surefire-reports" / \
            "TEST-org.apache.hertzbeat.alert.OtherTest.xml"
        other.write_text(testsuite([("org.apache.hertzbeat.alert.OtherTest", "runs", "pass")], [JUNIT],
                                   "2026-12-17T08:00:00"))
        report = compare(self.base.write(), self.cand.root)
        print(f"\n--- {self._testMethodName}\n" + "\n".join(l for l in report.lines if l.startswith("FAIL")))
        self.assertTrue(any(l.startswith("FAIL [classpath] candidate: hertzbeat-alerter has 2 distinct classpaths")
                            for l in report.lines))

    def test_overlapping_groups(self):
        self.cand.logs["Ga"] += stamp(T0, f"[INFO] --- surefire:3.2.5:test (default-test) @ {CORE} ---")
        self.assert_fails(("modules", "groups Ga and Gb both built ['hertzbeat-common-core']"))

    def test_empty_mojo_lines(self):
        self.cand.logs["Ga"] = stamp(T0, "[INFO] BUILD SUCCESS")
        self.base.logs["baseline"] = stamp(T0, "[INFO] BUILD SUCCESS")
        self.assert_fails(("modules", "candidate/Ga: no mojo execution lines in the log"),
                          ("modules", "baseline/baseline: no mojo execution lines in the log"),
                          ("modules", "baseline built 0 projects, fewer than 5 modules with tests"))

    def test_empty_jacoco(self):
        self.cand.jacoco[ALERTER] = 0
        self.assert_fails(("jacoco", "hertzbeat-alerter: jacoco.exec size baseline=4096 candidate=0"))

    def test_jacoco_instrumentation_error_in_log(self):
        self.cand.logs["Gb"] += ("java.lang.instrument.IllegalClassFormatException: Error while instrumenting "
                                 "org/apache/hertzbeat/common/Util with JaCoCo 0.8.11\n"
                                 "Caused by: java.lang.IllegalArgumentException: Unsupported class file major version 69\n")
        self.assert_fails(("jacoco", "candidate/logs/Gb.log: java.lang.instrument.IllegalClassFormatException"),
                          ("jacoco", "candidate/logs/Gb.log: Caused by: java.lang.IllegalArgumentException: "
                                     "Unsupported class file major version 69"))

    def test_failed_group(self):
        self.cand.timing[2] = ("Ga", 125, 400, 1)
        self.assert_fails(("timing", "candidate group Ga exited 1"))

    def test_timing_row_missing(self):
        self.cand.timing.pop()
        self.assert_fails(("timing", "candidate: group Ga has no timing row"))

    def test_collection_marker_missing(self):
        self.cand.complete = False
        self.assert_fails(("collection", "candidate: collection-complete marker missing"))

    def test_docker_container_methods_skipped_but_pure_method_passes(self):
        for run in (self.base, self.cand):
            run.cases[R2DBC] = [(c, n, "pass" if n == "shouldRejectIllegalSqlBeforeConnecting" or c != R2DBC_IT
                                 else "skipped") for c, n, _ in run.cases[R2DBC]]
        self.assert_fails(("docker", "baseline: MysqlR2dbcQueryExecutorIntegrationTest."
                                     "shouldRunReadOnlyQueriesAcrossCompatibilityMatrix has no executed testcase; "
                                     "experiment invalid"),
                          ("docker", "candidate: MysqlR2dbcQueryExecutorIntegrationTest.shouldReturnTimeoutErrorOnSlowQuery"),
                          ("docker", "candidate: MysqlR2dbcQueryExecutorIntegrationTest."
                                     "shouldSupportMysql8DefaultCachingSha2Users"))

    def test_docker_class_without_testcases(self):
        for run in (self.base, self.cand):
            run.cases[STARTUP] = [c for c in run.cases[STARTUP] if "MysqlMigration" not in c[0]]
        self.assert_fails(("docker", "baseline: MysqlMigrationUpgradeTest.upgradesUnscopedTokenRows has no executed "
                                     "testcase; experiment invalid (testcases seen in class: none)"))

    def test_module_with_only_skipped_cases(self):
        for run in (self.base, self.cand):
            run.cases[SPRING_MOD] = [("org.apache.hertzbeat.common.spring.BeanTest", "loads", "skipped")]
        self.assert_fails(("executed", "baseline: hertzbeat-common-spring has no executed (non-skipped) testcase"),
                          ("executed", "candidate: hertzbeat-common-spring has no executed (non-skipped) testcase"))

    def test_local_repo_artifact_changed(self):
        self.cand.jars_after = JARS.replace("1765958400.0 2048 " + M2_HB + "/hertzbeat-alerter",
                                            "1765958999.0 2050 " + M2_HB + "/hertzbeat-alerter")
        self.assert_fails(("local-repo", "~/.m2 HertzBeat artifact changed during the concurrent step"))

    def test_unparseable_xml(self):
        self.cand.write()
        broken = self.cand.root / "surefire" / CORE / "target" / "surefire-reports" / "TEST-Broken.xml"
        broken.write_text("<testsuite><testcase")
        report = compare(self.base.write(), self.cand.root)
        print(f"\n--- {self._testMethodName}\n" + "\n".join(l for l in report.lines if l.startswith("FAIL")))
        self.assertTrue(any(l.startswith("FAIL [xml] candidate: cannot parse") for l in report.lines))

    def test_jacoco_error_in_testsuite_system_out(self):
        self.cand.system_out["org.apache.hertzbeat.alert.RuleTest"] = \
            "java.lang.instrument.IllegalClassFormatException: Error while instrumenting org/apache/hertzbeat/alert/Rule"
        self.assert_fails(("jacoco", "candidate/surefire/hertzbeat-alerter/target/surefire-reports/"
                                     "TEST-org.apache.hertzbeat.alert.RuleTest.xml: java.lang.instrument."
                                     "IllegalClassFormatException"))

    def test_jacoco_error_in_surefire_output_file(self):
        self.base.output_files[f"{STARTUP}/target/surefire-reports/org.apache.hertzbeat.X-output.txt"] = \
            "java.lang.IllegalArgumentException: Unsupported class file major version 69\n"
        self.assert_fails(("jacoco", "baseline/surefire/hertzbeat-startup/target/surefire-reports/"
                                     "org.apache.hertzbeat.X-output.txt: java.lang.IllegalArgumentException: "
                                     "Unsupported class file major version 69"))

    def test_jacoco_sizes_missing_module_on_both_sides(self):
        for run in (self.base, self.cand):
            del run.jacoco[ALERTER]
        self.assert_fails(("jacoco", "baseline: jacoco-sizes.txt modules"),
                          ("jacoco", "candidate: jacoco-sizes.txt modules"))

    def test_empty_classpath_value(self):
        self.base.classpath[ALERTER] = []
        self.cand.classpath[ALERTER] = [""]
        self.assert_fails(("classpath", "baseline: surefire/hertzbeat-alerter/target/surefire-reports/"
                                        "TEST-org.apache.hertzbeat.alert.RuleTest.xml has an empty classpath"),
                          ("classpath", "candidate: surefire/hertzbeat-alerter/target/surefire-reports/"
                                        "TEST-org.apache.hertzbeat.alert.RuleTest.xml has an empty classpath"))

    def test_candidate_is_also_baseline(self):
        self.cand = baseline(self.tmp / "other")
        self.assert_fails(("collection", "candidate side is also variant 'baseline'"))


if __name__ == "__main__":
    unittest.main()
