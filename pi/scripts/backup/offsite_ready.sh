#!/bin/bash
stamp_path=/run/vanpi-offsite/next-check
# The private runtime stamp suppresses startup cost, not any admission check.
if (( EUID == 0 )) && [[ -f $stamp_path && ! -L $stamp_path && -O $stamp_path && -r $stamp_path ]]; then
  # EOF before 14 characters is required: reject overlong or NUL-delimited input.
  if ! IFS= read -r -d '' -n 14 stamp 2>/dev/null < "$stamp_path"; then
    stamp=${stamp%$'\n'}
    if [[ $stamp =~ ^[0123456789]{1,12}$ ]] && printf -v now '%(%s)T' -1 2>/dev/null &&
        (( 10#$stamp > now && 10#$stamp <= now + 900 )); then
      exit 1
    fi
  fi
fi
# ExecCondition treats exits 1–254 as normal skips. Only the launcher's
# explicit temporary refusal means skip; even a failed source/exec must alert.
if "${BASH_SOURCE[0]%/*}/offsite_backup.sh" schedule-condition; then
  exit 0
elif (( $? == 75 )); then
  exit 1
fi
exit 255
