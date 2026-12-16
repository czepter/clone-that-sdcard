#!/usr/bin/env bash
# End-to-end run: builds the real image, starts it with the restrictions of compose.yaml and feeds it
# real loop devices (/dev/loop42 is allow-listed, /dev/loop43 is not) from a privileged helper container.
#
#   tests/e2e/run.sh
#
# Needs docker with compose and a host that has loop devices. Takes about eight minutes. Only loop42
# and loop43 are touched. Everything the run creates is removed again, also after a failure.
#
# Environment:
#   E2E_PORT      host port on 127.0.0.1 (default 18431)
#   E2E_CAP_ADD   capabilities to add (default: those of compose.yaml); used to show that one is needed
#   E2E_QUICK=1   only the start-up import and the ownership checks
#   E2E_NO_BROWSER=1  skip the browser flow (it needs the ghcr.io/browserless/chromium image)
set -uo pipefail

REPO=$(cd "$(dirname "$0")/../.." && pwd)
PORT=${E2E_PORT:-18431}
CAPS=${E2E_CAP_ADD:-"SYS_ADMIN CHOWN DAC_OVERRIDE"}
BASE=http://127.0.0.1:$PORT
RUN_ID=$$
NAME=ingest-e2e-$RUN_ID
IMAGE=ingest-e2e:$RUN_ID
# Reads of the medium are throttled so that a copy of 200 MB takes about five seconds. That leaves
# time to pull the card or kill the service in the middle of it.
READ_LIMIT=40mb

TMP=$(mktemp -d)
JAR=$TMP/cookies.txt
LOG=$TMP/service.log
FAILURES=0
CHECKS=0

# ---------------------------------------------------------------- helpers

helper() {
    docker run --rm --privileged -v /dev:/dev -v "$TMP:/work" -v "$REPO/tests/e2e:/e2e:ro" ingest-dev /e2e/helper.sh "$@"
}

say() { printf '\n== %s\n' "$*"; }

pass() { CHECKS=$((CHECKS + 1)); printf '  ok    %s\n' "$*"; }
fail() { CHECKS=$((CHECKS + 1)); FAILURES=$((FAILURES + 1)); printf '  FAIL  %s\n' "$*"; }

# assert <description> <command...>: passes if the command succeeds. Stdin is passed on.
assert() {
    local what=$1; shift
    if "$@" >/dev/null 2>&1; then pass "$what"; else fail "$what"; fi
}

now_ms() { echo $(($(date +%s%N) / 1000000)); }

# wait_for <seconds> <command...>: polls until the command succeeds.
wait_for() {
    local limit=$1; shift
    local end=$(($(now_ms) + limit * 1000))
    while ! "$@" >/dev/null 2>&1; do
        [ "$(now_ms)" -lt "$end" ] || return 1
        sleep 0.1
    done
}

api() { # api METHOD PATH [JSON]
    curl -sS --max-time 10 -b "$JAR" -c "$JAR" -X "$1" "$BASE$2" \
        -H 'Content-Type: application/json' -H "Origin: $BASE" ${3:+--data "$3"}
}

# The body of a settings save, built from the settings as they are now: the filter edits .config, and the
# revision that the page would have been shown goes with it. restore_body <config> puts a saved config back.
settings_body() { api GET /api/settings | jq -c "{config: (.config | $1), revision: .revision}"; }
restore_body() { api GET /api/settings | jq -c --argjson c "$1" '{config: $c, revision: .revision}'; }

# newest import record of the given device, as JSON ("null" if there is none)
latest() { api GET "/api/imports?limit=1" | jq -c '.items[0]'; }
imports_total() { api GET "/api/imports?limit=1" | jq -r '.total'; }
import_by_id() { api GET "/api/imports/$1"; }
# newest record that has a result; "null" while the newest one is still running
finished() { latest | jq -e 'select(.result != null)'; }

device_gone() { curl -sS -b "$JAR" "$BASE/api/devices" | jq -e --arg n "$1" '[.items[].name] | index($n) | not'; }

running_job() { api GET /api/status | jq -e '.jobs[0]'; }
job_copying() { api GET /api/status | jq -e '.jobs[0] | select(.state=="copying" and .bytes_done > 5000000)'; }

in_container() { docker exec "$NAME" "$@"; }

target_folders() { find "$TMP/target" -mindepth 1 -maxdepth 1 -not -name '.incomplete' -printf '%f\n' | sort; }
incomplete_entries() { find "$TMP/target/.incomplete" -mindepth 1 -maxdepth 1 -printf '%f\n' 2>/dev/null | sort; }

no_service_mounts() { ! in_container grep -q ' /run/ingest/' /proc/mounts; }

cleanup() {
    local code=$?
    trap - EXIT
    docker stop -t 2 "$NAME-ui" >/dev/null 2>&1
    docker stop -t 5 "$NAME" >/dev/null 2>&1
    if [ "$FAILURES" != 0 ] && [ -f "$LOG" ]; then echo; echo "-- last service log lines"; tail -n 25 "$LOG"; fi
    helper cleanup >/dev/null 2>&1
    rmdir "$TMP" 2>/dev/null || { echo "Could not remove $TMP"; code=1; }
    docker rmi "$IMAGE" >/dev/null 2>&1
    exit "$code"
}
trap cleanup EXIT

start_service() {
    local args=(--rm -d --name "$NAME" --cap-drop ALL)
    local cap major
    for cap in $CAPS; do args+=(--cap-add "$cap"); done
    # The same rules as compose.yaml, plus loop devices (major 7), which compose has no use for.
    for major in 8 65 66 67 68 69 70 71 179 259 7; do args+=(--device-cgroup-rule "b $major:* r"); done
    args+=(
        --security-opt apparmor=unconfined --security-opt no-new-privileges:true
        --read-only --tmpfs /run:mode=755,size=16m --tmpfs /tmp:size=64m --memory 1g
        --device-read-bps "/dev/loop42:$READ_LIMIT"
        -v /dev:/dev:ro -v /run/udev:/run/udev:ro
        -v "$TMP/target:/target" -v "$TMP/data:/data"
        -e INGEST_UMASK=002 --stop-timeout 15
        -p "127.0.0.1:$PORT:8080"
    )
    docker run "${args[@]}" "$IMAGE" >/dev/null || return 1
    docker logs -f "$NAME" >> "$LOG" 2>&1 &
    wait_for 30 curl -fsS "$BASE/healthz"
}

# stop_service: docker stop, with the time it took and the exit code
stop_service() {
    docker wait "$NAME" > "$TMP/exit-code" &
    local waiter=$! t0
    t0=$(now_ms)
    docker stop "$NAME" >/dev/null
    wait "$waiter"
    STOP_MS=$(($(now_ms) - t0))
    STOP_CODE=$(cat "$TMP/exit-code")
    sleep 0.3 # let the log follower finish
}

fingerprint_ok() { # the running container carries what compose.yaml asks for
    local cfg
    cfg=$(cd "$REPO" && docker compose -f compose.yaml config --format json 2>/dev/null) || return 1
    docker inspect "$NAME" | jq -e --argjson c "$cfg" '
        .[0].HostConfig as $h | $c.services.ingest as $s
        | ($h.CapDrop == $s.cap_drop)
        and (($h.CapAdd | map(sub("^CAP_"; "")) | sort) == ($s.cap_add | sort))
        and (($h.SecurityOpt | sort) == ($s.security_opt | sort))
        and $h.ReadonlyRootfs == $s.read_only
        and (($s.device_cgroup_rules - $h.DeviceCgroupRules) == [])
        and (($s.tmpfs | map(split(":")[0]) | sort) == ($h.Tmpfs | keys | sort))
        and (($s.volumes | map(select(.source == "/dev" or .source == "/run/udev") | .target + ":ro") | sort)
             == ($h.Binds | map(select(startswith("/dev:") or startswith("/run/udev:")) | sub("^[^:]+:"; "")) | sort))' \
        >/dev/null
}

# audit <kind> <GET path>: the response has every field the UI reads (see audit.py)
audit() {
    local out
    if out=$(api GET "$2" | python3 "$REPO/tests/e2e/audit.py" "$1"); then pass "UI fields: $1"
    else fail "UI fields: $1"; sed 's/^/          /' <<<"$out"; fi
}

audit_stdin() { # audit_stdin <kind> <json>
    local out
    if out=$(python3 "$REPO/tests/e2e/audit.py" "$1" <<<"$2"); then pass "UI fields: $1"
    else fail "UI fields: $1"; sed 's/^/          /' <<<"$out"; fi
}

# ---------------------------------------------------------------- set up

say "Build"
(cd "$REPO" && docker build -q -t "$IMAGE" . >/dev/null && docker build -q --target dev -t ingest-dev . >/dev/null) \
    || { echo "build failed"; exit 1; }
SIZE=$(docker image inspect "$IMAGE" --format '{{.Size}}')
echo "  image size $((SIZE / 1000000)) MB"

for dev in loop42 loop43; do
    if [ -n "$(helper attached "$dev")" ]; then
        echo "/dev/$dev is in use. This run needs loop42 and loop43 to itself."; exit 1
    fi
done

say "Cards"
mkdir -p "$TMP/data"
cat > "$TMP/data/config.yaml" <<'YAML'
schema: 1
source:
  allow:
    - path: /dev/loop42
target:
  root: /target
  reserve_gb: 0
  owner: "1234:1234"
YAML
helper own-data || exit 1
helper prepare-target 1234:1234 || exit 1
helper build start 64 E2EA start || exit 1
helper build live 64 E2EB live || exit 1
helper build live2 64 E2EB live2 || exit 1
helper build decoy 64 DECOY decoy || exit 1
helper build big 256 E2EC big || exit 1
helper build big2 256 E2ED big2 || exit 1
helper build big3 256 E2EE big3 || exit 1
echo "  seven cards built"

# ---------------------------------------------------------------- start-up scan

say "Start-up scan: card and decoy are already in when the service starts"
helper attach start loop42 || exit 1
helper attach decoy loop43 || exit 1
start_service || { echo "service did not start"; docker logs "$NAME" 2>&1 | tail -20; exit 1; }
assert "the container carries the restrictions of compose.yaml" fingerprint_ok

api POST /api/setup '{"password":"e2e-password-1"}' >/dev/null
assert "setup logs in" bash -c "curl -sS -b '$JAR' '$BASE/api/session' | jq -e '.authenticated == true'"
assert "the UI is served" bash -c "curl -sS '$BASE/' | grep -qi '<html'"
assert "the page itself is not cached" bash -c "curl -sSI '$BASE/' | grep -qi '^cache-control: no-cache'"
UI_SCRIPT=$(curl -sS "$BASE/" | grep -o '/assets/[^"]*\.js' | head -1)
assert "the built script is served ($UI_SCRIPT)" test -n "$UI_SCRIPT"
assert "the script, whose name carries a hash, is cached for good" bash -c "curl -sSI '$BASE$UI_SCRIPT' | grep -qi '^cache-control:.*immutable'"
assert "the script is not sent with a wrong type" bash -c "curl -sSI '$BASE$UI_SCRIPT' | grep -qi '^content-type: .*javascript'"

wait_for 60 finished
REC=$(latest)
ID_START=$(jq -r .id <<<"$REC")
assert "the card present at start-up is imported and verified" jq -e '.result == "verified" and .device == "/dev/loop42"' <<<"$REC"
FOLDER=$(jq -r '.target_path | split("/") | last' <<<"$REC")
assert "target name follows {date}_{label}_{seq}" bash -c "[[ '$FOLDER' =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}_E2EA_001$ ]]"
assert "file contents, names and mtimes (ns) match the card, default excludes applied" helper compare start "$FOLDER"
assert "the folder and its files belong to target.owner (needs CHOWN)" bash -c \
    "[ \"\$(docker run --rm -v '$TMP:/work' ingest-dev sh -c 'stat -c %u:%g /work/target/$FOLDER /work/target/$FOLDER/DCIM /work/target/$FOLDER/zero.bin' | sort -u)\" = 1234:1234 ]"
assert "no .incomplete folder is left" bash -c "[ -z \"\$(find '$TMP/target/.incomplete' -mindepth 1 2>/dev/null)\" ]"
assert "nothing stays mounted after the import" no_service_mounts
assert "the manifest lists every copied file" bash -c "curl -sS -b '$JAR' '$BASE/api/imports/$ID_START/manifest' | jq -e 'length > 0'"

say "Every field the UI reads is in the responses"
audit session /api/session
audit status /api/status
STATUS_NOW=$(api GET /api/status)
assert "status names the card that is in, with its import" jq -e '[.media[] | select(.device == "/dev/loop42" and .allowed and .import.result == "verified")] | length == 1' <<<"$STATUS_NOW"
audit imports "/api/imports?limit=50"
audit import "/api/imports/$ID_START"
audit devices /api/devices
audit settings /api/settings
audit_stdin preview "$(api POST /api/settings/preview '{"template":"{date}_{label}_{seq}","date_format":"%Y-%m-%d"}')"
audit_stdin test-target "$(api POST /api/settings/test-target '{"root":"/target"}')"
assert "a template error comes back as {error} for the preview" bash -c \
    "curl -sS -b '$JAR' -X POST '$BASE/api/settings/preview' -H 'Content-Type: application/json' -H 'Origin: $BASE' --data '{\"template\":\"{nope}\",\"date_format\":\"%Y\"}' | jq -e '.error | length > 0'"
assert "the result filter works" bash -c "curl -sS -b '$JAR' '$BASE/api/imports?result=failed' | jq -e '.total == 0 and .items == []'"
# The decoy on loop43 must stay unimported for the whole run, so the button is tried on loop42,
# which is on the list already, and on a device that does not exist.
ALLOW=$(api POST /api/devices/allow '{"name":"loop42"}')
assert "the allow-list button answers with the rule" jq -e '.path == "/dev/loop42"' <<<"$ALLOW"
assert "it does not add a duplicate" jq -e '.config.source.allow == [{"path": "/dev/loop42"}]' <<<"$(api GET /api/settings)"
assert "the button on a device that is gone is a 404" test "$(curl -sS -o /dev/null -w '%{http_code}' -b "$JAR" -X POST "$BASE/api/devices/allow" -H 'Content-Type: application/json' -H "Origin: $BASE" --data '{"name":"loop99"}')" = 404
CHANNELS_BEFORE=$(api GET /api/settings | jq -c .config)
NEW_CHANNELS='[{"type":"webhook","url":"","token":""},{"type":"ntfy","url":"","topic":"","token":""},{"type":"smtp","host":"","port":587,"security":"starttls","username":"","password":"","from":"","to":""}]'
RESP=$(api PUT /api/settings "$(settings_body ".notify.channels += $NEW_CHANNELS")")
assert "three more channels, as the UI creates them, are accepted" jq -e --argjson c "$CHANNELS_BEFORE" '.config.notify.channels | length == ($c.notify.channels | length) + 3' <<<"$RESP"
audit_stdin settings "$RESP"
api PUT /api/settings "$(restore_body "$CHANNELS_BEFORE")" >/dev/null
assert "the original settings are back" jq -e --argjson c "$CHANNELS_BEFORE" '.config == $c' <<<"$(api GET /api/settings)"

say "Read-only access to the devices"
assert "the service can read the allow-listed device" in_container sh -c 'head -c 4096 /dev/loop42 >/dev/null'
assert "opening it for writing is refused (device cgroup)" in_container python -c \
    "import os,sys
try: os.open('/dev/loop42', os.O_WRONLY)
except PermissionError: sys.exit(0)
sys.exit(1)"
assert "the root file system is read-only" in_container sh -c '! touch /app/x 2>/dev/null'
assert "the health check passes" in_container python -m ingest healthcheck
assert "the service recorded the port it listens on" test "$(in_container cat /run/ingest/port)" = 8080

if [ -n "${E2E_QUICK:-}" ]; then
    assert "the start-up image is unchanged" helper unchanged start
    stop_service
    assert "clean stop with exit code 0" test "$STOP_CODE" = 0
    echo; echo "$((CHECKS - FAILURES)) of $CHECKS checks passed (quick run)"
    [ "$FAILURES" = 0 ]; exit
fi

# ---------------------------------------------------------------- live insertion

say "Live insertion: a new card is detected and imported"
helper detach loop42
assert "the removed card leaves the device list" wait_for 10 device_gone loop42
TOTAL0=$(imports_total)
helper attach live loop42
T0=$(now_ms)
wait_for 15 bash -c "[ \"\$(curl -sS -b '$JAR' '$BASE/api/imports?limit=1' | jq -r .total)\" -gt $TOTAL0 ]"
T_SEEN=$(($(now_ms) - T0))
wait_for 30 finished
T_DONE=$(($(now_ms) - T0))
REC=$(latest)
COPY_MS=$(jq -r '((.duration_s // 0) * 1000) | floor' <<<"$REC")
echo "  seen after $T_SEEN ms, verified after $T_DONE ms, import duration $COPY_MS ms"
assert "the insertion shows up as an import within 5 s" test "$T_SEEN" -le 5000
assert "verified within 5 s plus copy time" test "$T_DONE" -le $((5000 + COPY_MS + 1000))
assert "result is verified" jq -e '.result == "verified"' <<<"$REC"
FOLDER_LIVE=$(jq -r '.target_path | split("/") | last' <<<"$REC")
ID_LIVE=$(jq -r .id <<<"$REC")
assert "target name for the second card" bash -c "[[ '$FOLDER_LIVE' =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}_E2EB_001$ ]]"
assert "file contents and mtimes match" helper compare live "$FOLDER_LIVE"
helper detach loop42
assert "the card image is byte-identical after the import" helper unchanged live

# ---------------------------------------------------------------- already imported

say "The same card again"
FOLDERS_BEFORE=$(target_folders)
wait_for 10 device_gone loop42
helper attach live loop42
wait_for 30 bash -c "curl -sS -b '$JAR' '$BASE/api/imports?limit=1' | jq -e '.items[0] | select(.id != \"$ID_LIVE\" and .result != null)'"
REC=$(latest)
ID_DUP=$(jq -r .id <<<"$REC")
assert "result is already_imported" jq -e '.result == "already_imported"' <<<"$REC"
assert "it names the earlier folder" bash -c "echo '$(jq -c . <<<"$REC")' | grep -q '$FOLDER_LIVE'"
assert "no new folder was created" test "$(target_folders)" = "$FOLDERS_BEFORE"
helper detach loop42

# ---------------------------------------------------------------- config change

say "Settings change through the API"
STARTED=$(docker inspect -f '{{.State.StartedAt}}' "$NAME")
SETTINGS=$(api GET /api/settings)
RESP=$(api PUT /api/settings "$(settings_body '.target.template = "{label}_{seq}"')")
assert "PUT /api/settings is accepted without restart" jq -e '.config.target.template == "{label}_{seq}" and .restart_required == false' <<<"$RESP"
assert "the container was not restarted" test "$(docker inspect -f '{{.State.StartedAt}}' "$NAME")" = "$STARTED"
assert "the file on disk has the new template" in_container grep -q '{label}_{seq}' /data/config.yaml
assert "the config file is private (mode 600)" test "$(in_container stat -c %a /data/config.yaml)" = 600
assert "a template with an unknown placeholder is refused" bash -c \
    "curl -sS -o /dev/null -w '%{http_code}' -b '$JAR' -X PUT '$BASE/api/settings' -H 'Content-Type: application/json' -H 'Origin: $BASE' --data '$(settings_body '.target.template = "{nope}"')' | grep -q 422"
assert "a save with the revision of an older state is refused (409) and changes nothing" bash -c \
    "curl -sS -o /dev/null -w '%{http_code}' -b '$JAR' -X PUT '$BASE/api/settings' -H 'Content-Type: application/json' -H 'Origin: $BASE' --data '$(jq -c --arg r 0 '{config: .config, revision: $r}' <<<"$SETTINGS")' | grep -q 409"
assert "a save without a revision is refused (400)" bash -c \
    "curl -sS -o /dev/null -w '%{http_code}' -b '$JAR' -X PUT '$BASE/api/settings' -H 'Content-Type: application/json' -H 'Origin: $BASE' --data '$(jq -c '{config: .config}' <<<"$SETTINGS")' | grep -q 400"

# ---------------------------------------------------------------- changed card

say "A changed card is imported again, under the new template"
helper attach live2 loop42
wait_for 30 bash -c "curl -sS -b '$JAR' '$BASE/api/imports?limit=1' | jq -e '.items[0] | select(.id != \"$ID_DUP\" and .result == \"verified\")'"
REC=$(latest)
assert "verified, not already_imported" jq -e '.result == "verified"' <<<"$REC"
FOLDER2=$(jq -r '.target_path | split("/") | last' <<<"$REC")
assert "the new template is used without a restart (E2EB_001)" test "$FOLDER2" = E2EB_001
assert "the new folder holds all files, including the added one" helper compare live2 "$FOLDER2"
assert "the first import of that card is still there" test -d "$TMP/target/$FOLDER_LIVE"
helper detach loop42
assert "the changed card image is byte-identical" helper unchanged live2

# ---------------------------------------------------------------- removal during a copy

say "Card pulled during a large copy"
wait_for 10 device_gone loop42
helper attach big loop42
wait_for 30 job_copying
JOB=$(running_job)
ID_ABORT=$(jq -r .id <<<"$JOB")
echo "  copying, $(jq -r .bytes_done <<<"$JOB") bytes done"
audit_stdin job "$JOB"
audit status /api/status
audit devices /api/devices
assert "the device shows as being imported" bash -c "curl -sS -b '$JAR' '$BASE/api/devices' | jq -e '.items[] | select(.name == \"loop42\") | .in_use_by_import'"
assert "the incomplete folder exists while copying" test -d "$TMP/target/.incomplete/$ID_ABORT"
helper pull big loop42
wait_for 40 bash -c "curl -sS -b '$JAR' '$BASE/api/imports/$ID_ABORT' | jq -e '.result != null'"
REC=$(import_by_id "$ID_ABORT")
assert "the import is aborted" jq -e '.result == "aborted"' <<<"$REC"
assert "the error says what happened" jq -e '.error | length > 0' <<<"$REC"
assert "the incomplete folder is gone" test ! -e "$TMP/target/.incomplete/$ID_ABORT"
assert "no folder was created for it" bash -c "! find '$TMP/target' -maxdepth 1 -name '*E2EC*' | grep -q ."
assert "nothing stays mounted" no_service_mounts
helper detach loop42

# ---------------------------------------------------------------- cancel button

say "Cancel from the UI"
wait_for 10 device_gone loop42
helper attach big3 loop42
wait_for 30 job_copying
ID_CANCEL=$(jq -r .id <<<"$(running_job)")
assert "cancel is accepted (202)" test "$(curl -sS -o /dev/null -w '%{http_code}' -b "$JAR" -X POST "$BASE/api/imports/$ID_CANCEL/cancel" -H 'Content-Type: application/json' -H "Origin: $BASE" --data '{}')" = 202
wait_for 30 bash -c "curl -sS -b '$JAR' '$BASE/api/imports/$ID_CANCEL' | jq -e '.result != null'"
REC=$(import_by_id "$ID_CANCEL")
assert "the import is aborted" jq -e '.result == "aborted"' <<<"$REC"
audit import "/api/imports/$ID_CANCEL"
assert "the incomplete folder is gone" test ! -e "$TMP/target/.incomplete/$ID_CANCEL"
assert "cancelling a finished import is a 409" test "$(curl -sS -o /dev/null -w '%{http_code}' -b "$JAR" -X POST "$BASE/api/imports/$ID_CANCEL/cancel" -H 'Content-Type: application/json' -H "Origin: $BASE" --data '{}')" = 409
assert "the cancelled card is not mounted any more" no_service_mounts
helper detach loop42
assert "the card image is byte-identical after the cancel" helper unchanged big3

# ---------------------------------------------------------------- kill -9

say "Service killed in the middle of an import"
wait_for 10 device_gone loop42
helper attach big2 loop42
wait_for 30 job_copying
ID_KILL=$(jq -r .id <<<"$(running_job)")
docker kill -s KILL "$NAME" >/dev/null
wait_for 15 bash -c "! docker ps -aq --filter name=^$NAME\$ | grep -q ."
assert "the interrupted copy left its folder behind" test -d "$TMP/target/.incomplete/$ID_KILL"
start_service || { echo "service did not restart"; exit 1; }
assert "the session survived the restart" bash -c "curl -sS -b '$JAR' '$BASE/api/session' | jq -e '.authenticated == true'"
REC=$(import_by_id "$ID_KILL")
assert "the killed import is recorded as interrupted" jq -e '.result == "interrupted"' <<<"$REC"
assert "its incomplete folder is kept, nothing was deleted" test -d "$TMP/target/.incomplete/$ID_KILL"
assert "the card, still inserted, is imported again at start-up" wait_for 20 job_copying
ID_RETRY=$(jq -r .id <<<"$(running_job)")
assert "the retry is a new import" test "$ID_RETRY" != "$ID_KILL"

# ---------------------------------------------------------------- clean stop mid-import

say "docker stop in the middle of an import"
stop_service
echo "  stopped after $STOP_MS ms, exit code $STOP_CODE"
assert "stops within 10 s" test "$STOP_MS" -lt 10000
assert "exit code 0" test "$STOP_CODE" = 0
assert "the log ends with a clean stop" grep -q '"msg": "stopped"' "$LOG"
assert "its incomplete folder is kept" test -d "$TMP/target/.incomplete/$ID_RETRY"
start_service || { echo "service did not restart"; exit 1; }
REC=$(import_by_id "$ID_RETRY")
assert "the stopped import is recorded as interrupted" jq -e '.result == "interrupted"' <<<"$REC"
wait_for 60 bash -c "curl -sS -b '$JAR' '$BASE/api/imports?limit=1' | jq -e '.items[0] | select(.id != \"$ID_RETRY\" and .id != \"$ID_KILL\" and .result == \"verified\")'"
REC=$(latest)
assert "the third attempt is verified" jq -e '.result == "verified"' <<<"$REC"
assert "its files match the card" helper compare big2 "$(jq -r '.target_path | split("/") | last' <<<"$REC")"
helper detach loop42
assert "the card image is byte-identical after all of it" helper unchanged big2

# ---------------------------------------------------------------- allow-list

say "A device that is not on the allow-list"
DEVICES=$(api GET /api/devices)
assert "loop43 is listed, not allowed" jq -e '[.items[] | select(.name == "loop43")] | length == 1 and all(.allowed == false)' <<<"$DEVICES"
assert "every import came from loop42" bash -c "curl -sS -b '$JAR' '$BASE/api/imports?limit=100' | jq -e '[.items[].device] | unique == [\"/dev/loop42\"]'"
assert "the service never mounted loop43" bash -c "! grep -q loop43 '$LOG'"
assert "loop43 is not mounted now" bash -c "! docker exec '$NAME' grep -q loop43 /proc/mounts"
assert "the decoy image is byte-identical" helper unchanged decoy

# ---------------------------------------------------------------- browser

BROWSER_IMAGE=ghcr.io/browserless/chromium
if [ -z "${E2E_NO_BROWSER:-}" ] && docker image inspect "$BROWSER_IMAGE" >/dev/null 2>&1; then
    say "The real UI in a browser, against this service"
    # Two channels with secrets. The settings page shows them masked and must save them without change.
    SECRET_URL=http://127.0.0.1:9/e2e-secret-path
    SECRET_TOKEN=e2e-secret-token
    SECRET_SMTP=e2e-secret-smtp-password
    CHANNELS_SECRET=$(jq -nc --arg u "$SECRET_URL" --arg t "$SECRET_TOKEN" --arg p "$SECRET_SMTP" \
        '[{type:"webhook",url:$u,token:$t},{type:"smtp",host:"127.0.0.1",port:9,security:"none",username:"u",password:$p,from:"a@example.org",to:"b@example.org"}]')
    RESP=$(api PUT /api/settings "$(settings_body ".notify.channels = $CHANNELS_SECRET")")
    assert "two channels with secrets are saved" jq -e '.config.notify.channels | length == 2' <<<"$RESP"
    no_secret() { ! grep -q -e "$SECRET_TOKEN" -e "$SECRET_SMTP" -e e2e-secret-path; }
    assert "the API shows no secret in the clear" no_secret <<<"$RESP"
    # A card that is already imported, so that loop42 shows up in the device list.
    helper attach live loop42
    wait_for 30 bash -c "curl -sS -b '$JAR' '$BASE/api/imports?limit=1' | jq -e '.items[0] | select(.device == \"/dev/loop42\" and .result == \"already_imported\" and .id != \"$ID_DUP\")'"
    mkdir -p "$TMP/sync" && chmod 777 "$TMP/sync"
    docker run --rm --name "$NAME-ui" --network host -e NODE_PATH=/usr/src/app/node_modules \
        -v "$REPO/tests/e2e/ui.cjs:/ui.cjs:ro" -v "$TMP/sync:/sync" \
        --entrypoint node "$BROWSER_IMAGE" /ui.cjs "$BASE" e2e-password-1 /sync > "$TMP/ui.log" 2>&1 &
    UI_PID=$!
    # The page reads every view first. Then it asks for a large card, to watch the import from the page.
    if wait_for 120 test -e "$TMP/sync/ready"; then
        helper detach loop42
        wait_for 10 device_gone loop42
        helper attach big3 loop42
    fi
    if wait "$UI_PID"; then pass "browser flow"; else fail "browser flow"; fi
    sed 's/^/  /' "$TMP/ui.log"
    # The page changed the password and back, which ends every other session, also the one of this script.
    api POST /api/login '{"password":"e2e-password-1"}' >/dev/null
    REC=$(latest)
    assert "the card that the page watched was imported and verified" jq -e '.result == "verified" and .label == "E2EE" and .id != "'"$ID_RETRY"'"' <<<"$REC"
    assert "its files match the card" helper compare big3 "$(jq -r '.target_path | split("/") | last' <<<"$REC")"
    helper detach loop42
    assert "the card image is byte-identical after the page watched it" helper unchanged big3
    assert "saving from the page kept the stored webhook URL, token and SMTP password" in_container sh -c \
        "grep -q '$SECRET_URL' /data/config.yaml && grep -q '$SECRET_TOKEN' /data/config.yaml && grep -q '$SECRET_SMTP' /data/config.yaml"
    assert "the stored template is the one the page left" in_container grep -q "template: '{label}_{seq}'" /data/config.yaml
    SECRET_VIEW=$(api GET /api/settings)
    assert "the API still shows the secrets masked" no_secret <<<"$SECRET_VIEW"
    api PUT /api/settings "$(restore_body "$CHANNELS_BEFORE")" >/dev/null
    assert "the channels are back to the original" jq -e --argjson c "$CHANNELS_BEFORE" '.config.notify.channels == $c.notify.channels' <<<"$(api GET /api/settings)"
else
    echo; echo "(browser flow skipped: image $BROWSER_IMAGE not present or E2E_NO_BROWSER set)"
fi

# ---------------------------------------------------------------- stop

say "Idle stop"
helper detach loop43
stop_service
echo "  stopped after $STOP_MS ms, exit code $STOP_CODE"
assert "stops within 10 s" test "$STOP_MS" -lt 10000
assert "exit code 0" test "$STOP_CODE" = 0
assert "no container is left" bash -c "! docker ps -aq --filter name=^$NAME\$ | grep -q ."

echo
echo "$((CHECKS - FAILURES)) of $CHECKS checks passed"
[ "$FAILURES" = 0 ]
