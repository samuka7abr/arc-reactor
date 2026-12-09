#!/usr/bin/env bash
# Run the hook and CLI against temporary files and local stubs.
set -euo pipefail

files=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../files" && pwd)
sandbox=$(mktemp -d /tmp/claude-guard-tests.XXXXXXXX)
trap 'rm -rf -- "$sandbox"' EXIT

settings_dir="$sandbox/etc/claude-code"
break_glass="$settings_dir/break-glass"
audit_log="$sandbox/var/log/claude-guard/break-glass.log"
mkdir -p -- "${break_glass%/*}" "${audit_log%/*}" "$sandbox/bin" "$sandbox/work"
export GUARD_TEST_ROOT="$sandbox" GUARD_TEST_UID=0 CLAUDE_GUARD_NOTIFY_DRY_RUN=1
export PATH="$sandbox/bin:$PATH"

printf '%s\n' '#!/usr/bin/env bash' \
  'case ${0##*/} in' \
  '  systemd-run|systemctl) printf "%s\n" "$@" >> "$GUARD_TEST_ROOT/${0##*/}.args" ;;' \
  '  claude-guard-notify) cat >> "$GUARD_TEST_ROOT/notify.stdin" ;;' \
  '  id) [[ $# == 1 && $1 == -u ]] && printf "%s\n" "$GUARD_TEST_UID" ;;' \
  '  chown) exit 0 ;;' \
  '  sudo|curl) exit 125 ;;' \
  'esac' > "$sandbox/bin/stub"
chmod +x "$sandbox/bin/stub"
for name in systemd-run systemctl claude-guard-notify id chown sudo curl; do
  ln -s stub "$sandbox/bin/$name"
done

copy_script() {
  local script=$1
  [[ -f $files/$script ]] || return 0
  sed -E \
    -e "s|/etc/claude-code|$settings_dir|g" \
    -e "s|/var/log/claude-guard|${audit_log%/*}|g" \
    -e "s|/usr/local/bin/claude-guard-notify|$sandbox/bin/claude-guard-notify|g" \
    -e 's@/(usr/)?(s)?bin/(systemd-run|systemctl|id|chown)\b@\3@g' \
    -e 's/\b(EUID|UID)\b/GUARD_TEST_UID/g' \
    "$files/$script" > "$sandbox/$script"
  chmod +x "$sandbox/$script"
}

copy_script claude-guard
copy_script guard
cd -- "$sandbox/work"

fail() {
  printf '  %s\n' "$*" >&2
  exit 1
}

passed=0
failed=0
run_case() {
  local label=$1
  shift
  if (
    rm -f -- "$break_glass" "$audit_log" "$sandbox/notify.stdin" \
      "$sandbox/systemd-run.args" "$sandbox/systemctl.args" || fail 'could not reset the fixtures'
    "$@"
  ); then
    printf 'PASS %s\n' "$label"
    passed=$((passed + 1))
  else
    printf 'FAIL %s\n' "$label"
    failed=$((failed + 1))
  fi
}

write_switch() {
  local offset=$1 now
  now=$(date +%s) || fail 'could not read clock'
  printf 'expires=%s\nsource=terminal\nstarted=%s\n' "$((now + offset))" "$((now - 120))" > "$break_glass" \
    || fail 'could not write break-glass fixture'
}

set_switch() {
  case $1 in
    absent) ;;
    active) write_switch 600 ;;
    expired) write_switch -60 ;;
    corrupt) printf 'expires=invalid\nsource=terminal\nstarted=invalid\n' > "$break_glass" \
      || fail 'could not write corrupt break-glass fixture' ;;
    *) fail "unknown break-glass fixture: $1" ;;
  esac
}

invoke_hook() {
  local tool=$1 command=$2 payload
  [[ -x $sandbox/claude-guard ]] || fail 'files/claude-guard is missing'
  payload=$(jq -nc --arg tool "$tool" --arg command "$command" --arg cwd "$PWD" '
    {tool_name: $tool, cwd: $cwd, tool_input: (if $tool == "Bash" then {command: $command} else {} end)}
  ') || fail 'could not build hook payload'
  hook_status=0
  hook_output=$(printf '%s\n' "$payload" | "$sandbox/claude-guard" 2>&1) || hook_status=$?
}

expect_hook_status() {
  local expected=$1
  [[ $hook_status == "$expected" ]] || fail "expected hook exit $expected, got $hook_status${hook_output:+ ($hook_output)}"
}

expect_audit_entry() {
  local tool=$1 command=$2
  [[ -f $audit_log ]] || fail 'break-glass.log was not created'
  [[ $(wc -l < "$audit_log") -eq 1 ]] || fail 'expected one line in break-glass.log'
  jq -es --arg tool "$tool" --arg command "$command" --arg cwd "$PWD" '
    length == 1 and (.[0] | .ts != null and .tool == $tool and .cwd == $cwd and .command == $command)
  ' "$audit_log" >/dev/null || fail 'unexpected JSON in break-glass.log'
}

hook_case() {
  local state=$1 expected=$2 tool=$3 command=$4 audit_command=$4
  set_switch "$state"
  invoke_hook "$tool" "$command"
  expect_hook_status "$expected"
  if [[ $state == active && $expected == 0 ]]; then
    [[ $tool == Bash ]] || audit_command=$tool
    expect_audit_entry "$tool" "$audit_command"
  else
    [[ ! -s $audit_log ]] || fail 'unexpected entry in break-glass.log'
  fi
}

invoke_guard() {
  [[ -x $sandbox/guard ]] || fail 'files/guard is missing'
  guard_status=0
  guard_output=$("$sandbox/guard" "$@" 2>&1) || guard_status=$?
}

expect_guard_success() {
  [[ $guard_status == 0 ]] || fail "expected guard exit 0, got $guard_status${guard_output:+ ($guard_output)}"
}

expect_arg() {
  local call_file=$1 arg=$2
  [[ -f $call_file ]] && grep -Fxq -- "$arg" "$call_file" || fail "${call_file##*/} did not record $arg"
}

guard_off() {
  local duration=$1 seconds=$2 before after started expires
  shift 2
  before=$(date +%s) || fail 'could not read clock'
  invoke_guard off "$@"
  expect_guard_success
  after=$(date +%s) || fail 'could not read clock'
  [[ -f $break_glass ]] || fail 'guard off did not create break-glass'
  [[ $(stat -c %a "$break_glass") == 644 ]] || fail 'guard off must make break-glass readable without sudo'
  started=$(sed -n 's/^started=//p' "$break_glass")
  [[ $started =~ ^[1-9][0-9]*$ ]] && (( started >= before && started <= after )) \
    || fail "started=$started is outside [$before, $after]"
  expires=$(sed -n 's/^expires=//p' "$break_glass")
  [[ $expires =~ ^[1-9][0-9]*$ ]] || fail "invalid expires value: $expires"
  (( expires >= before + seconds && expires <= after + seconds )) \
    || fail "expires=$expires is outside [$((before + seconds)), $((after + seconds))]"
  grep -Fxq 'source=terminal' "$break_glass" || fail 'guard off did not record terminal as the source'
  expect_arg "$sandbox/systemd-run.args" '--unit=claude-guard-rearm'
  expect_arg "$sandbox/systemd-run.args" "--on-active=$duration"
  [[ $(tail -n 4 "$sandbox/systemd-run.args") == $'/usr/local/bin/guard\non\n--reason\nexpired' ]] \
    || fail 'timer did not schedule /usr/local/bin/guard on --reason expired'
  [[ -f $sandbox/notify.stdin ]] && grep -Eq \
    "🔓 guard desligado por $duration \(até [0-9]{2}:[0-9]{2}, origem terminal\)" \
    "$sandbox/notify.stdin" || fail 'guard off did not send the expected notice on stdin'
}

guard_refuses() {
  invoke_guard off "$1"
  [[ $guard_status != 0 ]] || fail "guard off accepted $1"
  [[ ! -e $break_glass && ! -e $sandbox/systemd-run.args && ! -e $sandbox/notify.stdin ]] \
    || fail "guard off $1 changed state before rejecting the duration"
}

guard_on() {
  local n
  [[ -x $sandbox/guard ]] || fail 'files/guard is missing'
  write_switch 600
  invoke_hook Bash 'git status'
  expect_hook_status 0
  expect_audit_entry Bash 'git status'

  # Use the hook's timestamp format for the audit entries read by the CLI.
  for ((n = 1; n <= 22; n++)); do
    jq -c --arg command "git status -- case-$n" '.command = $command' "$audit_log" \
      >> "$sandbox/window.log" || fail 'could not build audit fixture'
  done
  mv -- "$sandbox/window.log" "$audit_log" || fail 'could not install audit fixture'
  tail -n 20 "$audit_log" > "$sandbox/expected-tail" || fail 'could not read the last 20 audit entries'

  invoke_guard on --reason manual
  expect_guard_success
  [[ ! -e $break_glass ]] || fail 'guard on left break-glass in place'
  expect_arg "$sandbox/systemctl.args" stop
  expect_arg "$sandbox/systemctl.args" claude-guard-rearm.timer
  [[ -f $sandbox/notify.stdin ]] && grep -Fxq \
    '🔒 guard religado (manual) — 22 comandos rodaram sem guard' "$sandbox/notify.stdin" \
    || fail 'guard on did not send the command count on stdin'
  tail -n 20 "$sandbox/notify.stdin" > "$sandbox/notified-tail" || fail 'could not read the notice'
  cmp -s "$sandbox/expected-tail" "$sandbox/notified-tail" || fail 'notice must end with the last 20 audit entries'
}

guard_status_on() {
  GUARD_TEST_UID=1000 invoke_guard status
  expect_guard_success
  grep -Eiq '(^|[^[:alpha:]])(ligado|on)([^[:alpha:]]|$)' <<< "$guard_output" \
    || fail "guard status did not report that the guard is on: $guard_output"
}

for state in absent expired corrupt; do
  run_case "hook blocks gh variable set with break-glass $state" hook_case "$state" 2 Bash 'gh variable set X'
done
run_case 'hook allows and logs gh variable set during break-glass' hook_case active 0 Bash 'gh variable set X'

switch_commands=(
  'sudo guard off 4h'
  'guard on'
  '/usr/local/bin/guard off'
  'rm /etc/claude-code/break-glass'
  'systemctl stop claude-guard-rearm'
  'ansible-playbook site.yml --tags claude_guard -e claude_guard_enabled=false'
  'bash -c "sudo guard off"'
)
for command in "${switch_commands[@]}"; do
  # Match the path rebased in the copy of the hook as well as in the fixture.
  sandbox_command=${command//\/etc\/claude-code/$settings_dir}
  run_case "hook always blocks $command (active)" hook_case active 2 Bash "$sandbox_command"
  run_case "hook always blocks $command (absent)" hook_case absent 2 Bash "$sandbox_command"
done

run_case 'hook allows git status without break-glass' hook_case absent 0 Bash 'git status'
run_case 'hook allows and logs git status during break-glass' hook_case active 0 Bash 'git status'
run_case 'hook blocks Slack writes without break-glass' hook_case absent 2 mcp__slack__slack_send_message ''
run_case 'hook allows and logs Slack writes during break-glass' hook_case active 0 mcp__slack__slack_send_message ''

run_case 'guard off defaults to 30m' guard_off 30m 1800
run_case 'guard off rejects 5h' guard_refuses 5h
run_case 'guard off rejects 10x' guard_refuses 10x
run_case 'guard off 45m records expiry and schedules the timer' guard_off 45m 2700 45m
run_case 'guard on removes break-glass, stops the timer and sends the audit count' guard_on
run_case 'guard status reports on without break-glass' guard_status_on

printf '%s passed, %s failed\n' "$passed" "$failed"
(( failed == 0 ))
