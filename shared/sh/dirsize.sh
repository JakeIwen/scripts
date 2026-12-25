#!/bin/bash
# Disk usage of the current directory's entries, with a grand total.

usage() {
    printf 'usage: dirsize [-fs]\n  -f  include regular files\n  -s  sort by size, largest first\n' >&2
    exit 2
}

include_files=false
by_size=false
while getopts ':fs' option; do
    case $option in
        f) include_files=true ;;
        s) by_size=true ;;
        *) usage ;;
    esac
done
[ "$OPTIND" -gt "$#" ] || usage

# A glob in such a directory matches nothing, which would look like "empty".
if [[ ! -r . || ! -x . ]]; then
    echo 'dirsize: current directory is not readable and searchable' >&2
    exit 1
fi

shopt -s dotglob nullglob
items=()
for name in *; do
    # Both tests follow symlinks to choose; du then measures the link itself.
    [[ -d $name || ( $include_files == true && -f $name ) ]] || continue
    if [[ $name == *$'\n'* ]]; then
        printf 'dirsize: name contains a newline: %q\n' "$name" >&2
        exit 1
    fi
    items+=("$name")
done
# du with no operands would measure the current directory itself.
[ "${#items[@]}" -gt 0 ] || exit 0

if ! $by_size; then
    exec sudo du -hsc -- "${items[@]}"
fi

set -o pipefail
status=0
rows=$(command sudo du -hsc -- "${items[@]}") || status=$?
if [[ $rows == *$'\n'* ]]; then
    # The last row is du's grand total, which stays at the bottom.
    printf '%s\n' "${rows%$'\n'*}" | sort -hr || exit $?
    rows=${rows##*$'\n'}
fi
if [[ -n $rows ]]; then
    printf '%s\n' "$rows" || exit $?
fi
exit "$status"
