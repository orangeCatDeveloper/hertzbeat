#!/usr/bin/env bash

# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

set -uo pipefail

variant=$1
out=${2:-exp-out}
collect_failed=0
fail_collect() {
  echo "collection failed: $1" >&2
  collect_failed=1
}

rm -rf "$out" && mkdir -p "$out/logs" "$out/surefire" || exit 1
echo "$variant" > "$out/variant.txt" || exit 1
: > "$out/timing.tsv" || exit 1
split_flags='-Dmaven.test.skip=false -Daether.syncContext.named.factory=file-lock'

{ nproc && lscpu | grep 'Model name' && free -m; } | tee "$out/env.txt" || fail_collect env
vmstat -t 5 > "$out/vmstat.txt" &
samplers=$!
( while sleep 5; do echo "$(date +%s) $(free -m | awk '/^Mem:/{print $3}')"; done ) > "$out/mem-used-mb.txt" &
samplers="$samplers $!"
trap 'kill $samplers 2>/dev/null' EXIT

# Each argument is name=command; groups run concurrently and every exit code is checked.
run_groups() {
  local names=() pids=() spec name failed=0 i rc
  for spec in "$@"; do
    name=${spec%%=*}
    (
      start=$(date +%s.%N)
      bash -c "${spec#*=}" 2>&1 \
        | while IFS= read -r line || [ -n "$line" ]; do printf '%(%s)T %s\n' -1 "$line"; done > "$out/logs/$name.log"
      rc=${PIPESTATUS[0]}
      printf '%s\t%s\t%s\t%s\n' "$name" "$start" "$(date +%s.%N)" "$rc" >> "$out/timing.tsv"
      exit "$rc"
    ) &
    names+=("$name")
    pids+=($!)
  done
  for i in "${!pids[@]}"; do
    wait "${pids[$i]}"
    rc=$?
    echo "group ${names[$i]} exit $rc"
    if [ "$rc" -ne 0 ]; then
      failed=1
      echo "::group::tail of ${names[$i]}.log"
      tail -n 200 "$out/logs/${names[$i]}.log"
      echo "::endgroup::"
    fi
  done
  return $failed
}

snapshot_local_repo() (
  set -eo pipefail
  find "$HOME/.m2/repository/org/apache/hertzbeat" -type f -name 'hertzbeat-*.jar' -printf '%T@ %s %p\n' \
    | sort -k3 > "$out/$1"
)

split_into() {
  run_groups "install=mvnd clean -B install -pl '!hertzbeat-e2e' -DskipTests --file pom.xml" || return 1
  # Stop the daemons so -DskipTests from the install cannot leak into the test run.
  mvnd --stop || fail_collect "mvnd --stop"
  snapshot_local_repo jars-before.txt || fail_collect jars-before.txt
  local spec groups=()
  for spec in "$@"; do
    groups+=("${spec%%=*}=mvnd -B package -pl '${spec#*=}' $split_flags --file pom.xml")
  done
  run_groups "${groups[@]}"
  local rc=$?
  snapshot_local_repo jars-after.txt || fail_collect jars-after.txt
  return $rc
}

collect() (
  set -eo pipefail
  find . -path ./exp-out -prune -o \( -path '*/target/surefire-reports/TEST-*.xml' -o -path '*/target/surefire-reports/*-output.txt' \) -print \
    | sed 's|^\./||' | xargs -r cp --parents -t "$out/surefire"

  find . -path ./hertzbeat-e2e -prune -o -path ./web-app -prune -o -path ./mcp-servers -prune -o \
    -type d -path '*/src/test/java' -print | sed 's|^\./||; s|/src/test/java$||' | sort > "$out/test-dirs.txt"
  : > "$out/modules-with-tests.txt"
  while read -r module; do
    first=$(find "$module/src/test/java" -type f \
      \( -name '*Test.java' -o -name 'Test*.java' -o -name '*Tests.java' -o -name '*TestCase.java' \) -print -quit)
    if [ -n "$first" ]; then
      echo "$module" >> "$out/modules-with-tests.txt"
    fi
  done < "$out/test-dirs.txt"
  rm "$out/test-dirs.txt"
  test -s "$out/modules-with-tests.txt"

  : > "$out/jacoco-sizes.txt"
  while read -r module; do
    if [ -f "$module/target/jacoco.exec" ]; then
      echo "$(stat -c %s "$module/target/jacoco.exec") $module" >> "$out/jacoco-sizes.txt"
    else
      echo "-1 $module" >> "$out/jacoco-sizes.txt"
    fi
  done < "$out/modules-with-tests.txt"
)

case "$variant" in
  baseline)
    run_groups "baseline=mvnd clean -B package -pl '!hertzbeat-e2e' -Dmaven.test.skip=false --file pom.xml"
    ;;
  split5)
    split_into \
      "G0=!hertzbeat-e2e,!hertzbeat-alerter,!hertzbeat-manager,!hertzbeat-ai-gateway,!hertzbeat-startup" \
      "G1=hertzbeat-alerter" \
      "G2=hertzbeat-manager" \
      "G3=hertzbeat-ai-gateway" \
      "G4=hertzbeat-startup"
    ;;
  split2)
    split_into \
      "Ga=hertzbeat-alerter,hertzbeat-manager,hertzbeat-startup" \
      "Gb=!hertzbeat-e2e,!hertzbeat-alerter,!hertzbeat-manager,!hertzbeat-startup"
    ;;
  concurrent)
    run_groups "concurrent=mvnd clean -B verify -b concurrent -pl '!hertzbeat-e2e' -Dmaven.test.skip=false --file pom.xml"
    ;;
  concurrentpkg)
    run_groups "concurrentpkg=mvnd clean -B package -b concurrent -pl '!hertzbeat-e2e' -Dmaven.test.skip=false --file pom.xml"
    ;;
  *)
    echo "unknown variant: $variant" >&2
    exit 2
    ;;
esac
status=$?

collect
crc=$?
[ "$crc" -eq 0 ] || fail_collect "surefire reports, modules-with-tests or jacoco sizes (exit $crc)"
if [ "$collect_failed" -eq 0 ]; then
  touch "$out/collection-complete" || collect_failed=1
fi

[ "$status" -eq 0 ] && [ "$collect_failed" -eq 0 ]
