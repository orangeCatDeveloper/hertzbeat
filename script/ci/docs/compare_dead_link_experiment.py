# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Summarize or compare dead link experiment artifacts.

summary <dir>            per-variant totals and the dead link list
compare <base> <other>   (file, link, status) differences between two variants
"""

import json
import os
import re
import sys

ANSI = re.compile(r"\x1b\[[0-9;]*m")
COUNT = re.compile(r"^(\d+) links checked\.$")
DEAD = re.compile(r"^\[✖\] (.*) → Status: (.*)$")


def read_list(path):
    with open(path, encoding="utf-8") as f:
        return [line for line in f.read().split("\n") if line]


def load(artifact):
    """Returns {file: {"state", "count", "dead": {link: code}, "status": {link: (status, code)} or None}}."""
    files = read_list(os.path.join(artifact, "to_check.txt"))
    results_path = os.path.join(artifact, "results.json")
    runs = {}
    if os.path.exists(results_path):
        with open(results_path, encoding="utf-8") as f:
            data = json.load(f)
        for file in files:
            if file in data["files"]:
                results = data["files"][file]
                runs[file] = {
                    "state": "done",
                    "count": len(results),
                    "dead": {r["link"]: str(r["statusCode"]) for r in results if r["status"] == "dead"},
                    "status": {r["link"]: (r["status"], str(r["statusCode"])) for r in results},
                }
            else:
                runs[file] = {"state": "failed" if file in data["failed"] else "missing",
                              "count": None, "dead": {}, "status": None}
        return runs, data["distinctChecks"]
    for number, file in enumerate(files, start=1):
        out = os.path.join(artifact, "out", f"{number}.out")
        if not os.path.exists(os.path.join(artifact, "out", f"{number}.exit")):
            runs[file] = {"state": "missing", "count": None, "dead": {}, "status": None}
            continue
        with open(out, encoding="utf-8", errors="replace") as f:
            lines = ANSI.sub("", f.read()).split("\n")
        counts = [int(m.group(1)) for m in map(COUNT.match, lines) if m]
        dead = dict(m.groups() for m in map(DEAD.match, lines) if m)
        runs[file] = {"state": "done" if counts else "failed",
                      "count": counts[0] if counts else None, "dead": dead, "status": None}
    return runs, None


def summary(artifact):
    runs, distinct = load(artifact)
    states = [run["state"] for run in runs.values()]
    print(f"files_listed={len(runs)} done={states.count('done')} failed={states.count('failed')} "
          f"missing={states.count('missing')} links_checked_sum={sum(r['count'] or 0 for r in runs.values())} "
          f"dead_links={sum(len(r['dead']) for r in runs.values())} distinct_checks={distinct}")
    for file, run in runs.items():
        if run["state"] != "done":
            print(f"{run['state'].upper()}: {file}")
        for link, code in run["dead"].items():
            print(f"DEAD: {file} {link} → Status: {code}")
    return runs, distinct


def describe(run, link):
    if run["state"] != "done":
        return f"<file {run['state']}>"
    if link in run["dead"]:
        return f"dead {run['dead'][link]}"
    if run["status"] is not None:
        return " ".join(run["status"][link]) if link in run["status"] else "<link not extracted>"
    return "not dead (quiet output)"


def compare(base_dir, other_dir):
    base, _ = load(base_dir)
    other, _ = load(other_dir)
    status_differs, only_base, only_other = [], [], []
    for file in sorted(set(base) | set(other)):
        b, o = base.get(file), other.get(file)
        if b is None or o is None:
            (only_base if o is None else only_other).append(f"{file} <not in to_check.txt>")
            continue
        if b["state"] != o["state"] or b["count"] != o["count"]:
            status_differs.append(f"{file} file: {b['state']}/{b['count']} links vs {o['state']}/{o['count']} links")
        for link in sorted(set(b["dead"]) | set(o["dead"])):
            in_base, in_other = link in b["dead"], link in o["dead"]
            known_elsewhere = (b if not in_base else o)["status"] is not None
            line = f"{file} {link}: {describe(b, link)} vs {describe(o, link)}"
            if in_base and in_other:
                if b["dead"][link] != o["dead"][link]:
                    status_differs.append(line)
            elif known_elsewhere:
                status_differs.append(line)
            else:
                (only_base if in_base else only_other).append(line)
    for title, rows in (("both present, status differs", status_differs),
                        (f"dead only in {base_dir}", only_base), (f"dead only in {other_dir}", only_other)):
        print(f"== {title}: {len(rows)}")
        for row in rows:
            print(f"  {row}")
    return not (status_differs or only_base or only_other)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "summary":
        summary(sys.argv[2])
    elif len(sys.argv) == 4 and sys.argv[1] == "compare":
        sys.exit(0 if compare(sys.argv[2], sys.argv[3]) else 1)
    else:
        sys.exit(__doc__)
