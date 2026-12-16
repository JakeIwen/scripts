#!/bin/bash
# ExecCondition treats exits 1–254 as normal skips. Only the launcher's
# explicit temporary refusal means skip; even a failed source/exec must alert.
if "${BASH_SOURCE[0]%/*}/offsite_backup.sh" schedule-ready; then
  exit 0
elif (( $? == 75 )); then
  exit 1
fi
exit 255
