#!/bin/bash
# dirsize.sh selects entries, passes them to one sudo du, and optionally sorts
# the rows while keeping du's total last.

set -eu

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
test_root=$(mktemp -d)
trap 'chmod 700 "$test_root/fixture" 2>/dev/null || :; rm -rf "$test_root"' EXIT
# shellcheck source=../../pi/tests/lib.sh
source "$repo_root/pi/tests/lib.sh"
script="$repo_root/shared/sh/dirsize.sh"

bin="$test_root/bin"; mkdir -p "$bin"
# Stand-in sudo: logs the command and runs it; TEST_SUDO picks a failure.
cat > "$bin/sudo" <<'EOF2'
#!/bin/bash
printf '%s %s %s\n' "$1" "$2" "$3" >> "$TEST_SUDO_LOG"
case ${TEST_SUDO:-} in
  refuse) echo 'sudo: refused' >&2; exit 1 ;;
  partial) printf '4.0K\ta\n2.0M\tb\n2.0M\ttotal\n'; echo 'du: denied' >&2; exit 1 ;;
  total-only) printf '0B\ttotal\n'; exit 1 ;;
esac
exec "$@"
EOF2
chmod +x "$bin/sudo"
export PATH="$bin:$PATH" TEST_SUDO_LOG="$test_root/sudo.log" LC_ALL=C

# Sets out, err and status from one run in the current directory.
run() {
  : > "$TEST_SUDO_LOG"
  status=0
  out=$(/bin/bash "$script" "$@" 2>"$test_root/err") || status=$?
  err=$(<"$test_root/err")
}

# The names column of $out, joined with "|".
names() { printf '%s\n' "$out" | cut -f2 | tr '\n' '|'; }

mkdir "$test_root/empty" "$test_root/fixture" "$test_root/outside"
cd "$test_root/empty" || fail 'cd empty'
run -fs
assert_eq 0 "$status" 'empty directory succeeds'
assert_eq '' "$out$err" 'empty directory is silent'
assert_eq '' "$(<"$TEST_SUDO_LOG")" 'empty directory runs no du'

mkdir total
: > .dotfile
run -fs
assert_eq 0 "$status" 'an entry named total succeeds'
assert_eq 2 "$(printf '%s\n' "$out" | cut -f2 | grep -cx total)" 'both totals survive'
[[ $out == *$'\t.dotfile\n'* && $out == *$'\ttotal' ]] || fail 'hidden file or final total missing'

cd "$test_root/fixture" || fail 'cd fixture'
mkdir -- .hidden 'two words' -dash
head -c 8192 /dev/zero > .hidden/data
head -c 2097152 /dev/zero > 'two words/data'
head -c 921600 /dev/zero > ./-dash/data
head -c 4096 /dev/zero > 'file one'
head -c 3145728 /dev/zero > "$test_root/outside/data"
ln -s "$test_root/outside" dirlink
ln -s "$test_root/outside/data" filelink
ln -s missing dangling

run
assert_eq 0 "$status" 'default succeeds'
assert_eq '-dash|.hidden|dirlink|two words|total|' "$(names)" 'directories in glob order'
assert_eq "$(du -hsc -- -dash .hidden dirlink 'two words')" "$out" 'output is du of the selection'
assert_eq 'du -hsc --' "$(<"$TEST_SUDO_LOG")" 'one sudo du'

run -f
assert_eq '-dash|.hidden|dirlink|file one|filelink|two words|total|' "$(names)" '-f adds files'
printf '%s\n' "$out" | awk -F'\t' '$2 ~ /link$/ && $1 ~ /M/ { exit 1 }' ||
  fail "a link was followed: $out"

run -s
assert_eq 0 "$status" '-s succeeds'
assert_eq 'two words|-dash|.hidden|dirlink|total|' "$(names)" '-s sorts by size, total last'

for flags in -sf -fs '-f -s' '-s -f'; do
  # shellcheck disable=SC2086
  run $flags
  assert_eq 0 "$status" "$flags succeeds"
  case $(names) in
    'two words|-dash|.hidden|file one|'*'|total|') ;;
    *) fail "$flags order: $(names)" ;;
  esac
  assert_eq 7 "$(printf '%s\n' "$out" | wc -l | tr -d ' ')" "$flags row count"
done

for args in -x -fx extra '-f extra' '-- -f' -; do
  # shellcheck disable=SC2086
  run $args
  assert_eq 2 "$status" "$args is a usage error"
  assert_eq '' "$out" "$args prints nothing to stdout"
  [[ $err == 'usage: dirsize [-fs]'* ]] || fail "$args usage text: $err"
  assert_eq '' "$(<"$TEST_SUDO_LOG")" "$args runs no du"
done

export TEST_SUDO=refuse
for flags in -f -s; do
  run "$flags"
  assert_eq 1 "$status" "$flags refusal status"
  assert_eq '' "$out" "$flags refusal has no output"
  assert_eq 'sudo: refused' "$err" "$flags refusal keeps stderr"
done
TEST_SUDO=partial
run -s
assert_eq 1 "$status" 'partial failure status'
assert_eq $'2.0M\tb\n4.0K\ta\n2.0M\ttotal' "$out" 'partial rows are sorted'
assert_eq 'du: denied' "$err" 'partial failure keeps stderr'
TEST_SUDO=total-only
run -s
assert_eq $'0B\ttotal' "$out" 'a lone total prints once'
unset TEST_SUDO

: > $'bad\nname'
run
assert_eq 0 "$status" 'unselected newline name is ignored'
run -f
assert_eq 1 "$status" 'newline name is refused'
assert_eq '' "$out" 'newline name prints no rows'
[[ $err == *'contains a newline'* ]] || fail "newline message: $err"

# Root passes permission tests, so this refusal cannot be provoked there.
if [[ $(id -u) -ne 0 ]]; then
  for mode in 300 600; do
    chmod "$mode" "$test_root/fixture"
    # A shell already inside keeps its cwd after the mode changes.
    run
    chmod 700 "$test_root/fixture"
    assert_eq 1 "$status" "mode $mode cwd fails"
    [[ $err == *'not readable and searchable'* ]] || fail "mode $mode message: $err"
  done
fi

echo 'dirsize tests passed'
