#!/usr/bin/env bash
# usage: run_trial.sh <label> <solution-dir or "nop">  -> prints reward and pytest summary
set -uo pipefail
S=${S:-$(pwd)}
label=$1; sol=$2; out=$S/trials/$label; rm -rf $out; mkdir -p $out
a=$(docker run -d --network none rl-agent sleep infinity)
if [ "$sol" != nop ]; then
  docker cp "$sol" $a:/solution >/dev/null
  docker exec $a bash /solution/solve.sh > $out/solve.log 2>&1 || echo "solve.sh failed" >> $out/solve.log
fi
docker cp $a:/app $out/app >/dev/null; docker rm -f $a >/dev/null
v=$(docker create --network none --cpus ${CPUS:-2} --memory 2g rl-verifier bash /tests/test.sh)
docker cp $out/app/. $v:/app >/dev/null
docker start -a $v > $out/verifier.log 2>&1
docker cp $v:/logs/verifier $out/logs >/dev/null 2>&1; docker rm -f $v >/dev/null
echo "$label reward=$(cat $out/logs/reward.txt 2>/dev/null || echo MISSING)"
grep -E "passed|failed|error" $out/verifier.log | tail -1
