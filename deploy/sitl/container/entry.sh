#!/bin/bash
# Inside the SITL test container.
#   check             what is installed, and that the container is closed off
#   test <pytest...>  the GCS's own tests, against a new throwaway database
# Neither of those starts the simulator. This one does, for an approved stage:
#   sitl <G1..G4|LQ> <search|delivery> <pytest...>
set -euo pipefail
PG=/usr/lib/postgresql/18/bin
export PGDATA=/work/pg PGHOST=127.0.0.1 PGUSER=gcs

start_database() {
  $PG/initdb --username=gcs --auth=trust --encoding=UTF8 > /dev/null
  $PG/pg_ctl start --wait --silent -l /work/pg.log \
    -o "-c listen_addresses=127.0.0.1 -c port=5432 -c unix_socket_directories=/work -c fsync=off"
  $PG/createdb nidar_gcs_itest
  $PG/psql -q -d nidar_gcs_itest -c "CREATE EXTENSION postgis"
  local id
  id=$($PG/psql -At -d nidar_gcs_itest -c \
    "SELECT current_database(), host(inet_server_addr()), inet_server_port(), postgis_lib_version()")
  echo "database: $id"
  [ "$id" = "nidar_gcs_itest|127.0.0.1|5432|3.6.2" ] || { echo "UNEXPECTED DATABASE"; exit 4; }
}

copy_project() {  # /repo is read-only; tests get their own copy
  mkdir -p /work/gcs
  tar -C /repo --exclude=__pycache__ --exclude=node_modules --exclude=.venv -cf - . \
    | tar -C /work/gcs -xf -
  cd /work/gcs
}

verify_simulator() {
  local want have
  want=$(sed -n 's/^sha256: //p' /opt/sitl/build-record.txt)
  have=$(sha256sum /opt/sitl/arducopter | cut -d' ' -f1)
  [ "$want" = "$have" ] || { echo "SIMULATOR DIFFERS FROM ITS BUILD RECORD"; exit 5; }
  [ ! -x /opt/sitl/arducopter ] || { echo "SIMULATOR IS EXECUTABLE"; exit 5; }
}

run_stage() {  # $1 approved stage, $2 fleet, rest: pytest
  local stage=$1 fleet=$2 run=/evidence/sitl sha result=0; shift 2
  [ -w /evidence ] && [ -d /exec ] || { echo "no evidence folder or /exec"; exit 6; }
  sha=$(sed -n 's/^sha256: //p' /opt/sitl/build-record.txt)
  install -m 0500 /opt/sitl/arducopter /exec/arducopter
  cp /opt/sitl/build-record.txt /evidence/
  export PYTHONPATH=/work/gcs
  # Stays running: SITL exits when the program that started it has gone.
  python deploy/sitl/sitl_fleet.py start --executable /exec/arducopter --sha256 "$sha" \
    --copter-parm /opt/sitl/copter.parm --run-dir "$run" --fleet "$fleet" --approved-stage "$stage" &
  local launcher=$!
  until [ -e "$run/sitl_fleet.json" ]; do
    kill -0 $launcher 2>/dev/null || { echo "THE FLEET DID NOT START"; return 7; }
    sleep 0.2
  done
  RESCUESWARM_SITL_STAGE=$stage RESCUESWARM_SITL_FLEET=$fleet CONNECTION__SITL_MANIFEST_FILE=$run/sitl_fleet.json \
    CONNECTION__SITL_EXECUTABLE_PATH=/exec/arducopter CONNECTION__SITL_EXECUTABLE_SHA256=$sha \
    python -m pytest "$@" -s -v -p no:cacheprovider -rfEs 2>&1 | tee /evidence/pytest.log || result=1
  python deploy/sitl/sitl_fleet.py stop --executable /exec/arducopter --sha256 "$sha" \
    --run-dir "$run" || { result=1; kill $launcher 2>/dev/null || true; }
  wait $launcher || result=1
  return $result
}

case "${1:-check}" in
  check)
    verify_simulator
    grep -v '^ ' /opt/sitl/build-record.txt | grep -v '^submodules'
    echo "version text: $(grep -aoE 'ArduCopter V[0-9.]+' /opt/sitl/arducopter | sort -u)"
    echo "simulator: matches its record, not executable"
    echo "network: $(ls /sys/class/net | tr '\n' ' ')"
    echo "serial devices: $(ls /dev | grep -cE '^tty(S|USB|ACM)' || true)"
    echo "user: $(id -un); .env present: $([ -e /repo/.env ] && echo YES || echo no)"
    python --version
    start_database
    ;;
  test)
    shift
    verify_simulator
    copy_project
    start_database
    export ENABLE_DRONE_CONNECTIONS=false PYTHONPATH=/work/gcs
    if printf '%s\n' "$@" | grep -q 'tests/integration'; then
      export TEST_DATABASE_URL=postgresql+asyncpg://gcs@127.0.0.1:5432/nidar_gcs_itest
    fi
    python -m pytest "$@" -q -p no:cacheprovider -rfE
    ;;
  sitl)
    shift
    [[ "${1:-}" =~ ^(G[1-4]|LQ)$ && $# -ge 3 ]] || { echo "sitl <G1..G4|LQ> <fleet> <pytest...>"; exit 2; }
    verify_simulator
    copy_project
    start_database
    export ENABLE_DRONE_CONNECTIONS=false
    export TEST_DATABASE_URL=postgresql+asyncpg://gcs@127.0.0.1:5432/nidar_gcs_itest
    run_stage "$@"
    ;;
  *) echo "unknown command: $1"; exit 2 ;;
esac
