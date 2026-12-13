# shellcheck shell=bash
# The write-time text check for lane scripts that post to GitHub with the gh
# CLI, outside the bus write guard (loom#3845). Source this file, then run
#
#   public_text_ok --title-file F --body-file F    before gh issue/pr create
#   public_text_ok --comment-file F                before gh ... comment
#
# before each write. It runs bus/check_text.py over bus/text.py's rules and
# the shared deny-list the bus guard reads, and returns 0 only when every
# text is clean. A hit or a check that cannot run returns non-zero, with a
# line on stderr naming the rule and the field, never the matched text; the
# caller then posts nothing. Keep this to bash 3.2.
#
# LOOM_ROOT names the Loom checkout (default: the folder above this file). A
# lane pod or cluster runner (LOOM_SSM_DIR) holds no AWS session: the
# deny-list is read from its copy there through the AWS CLI stand-in in
# lanes/k8s/ssm-dir-bin, as leak_scan in lanes/run_lane.sh does.
# The checkout is found when this file is sourced, so a caller that changes
# directory later still finds it.
PUBLIC_TEXT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
public_text_ok() {
  local root="${LOOM_ROOT:-$PUBLIC_TEXT_ROOT}"
  if [ -n "${LOOM_SSM_DIR:-}" ]; then
    PATH="$root/lanes/k8s/ssm-dir-bin:$PATH" PYTHONPATH="$root" \
      python3 -B -m bus.check_text "$@"
    return
  fi
  PYTHONPATH="$root" python3 -B -m bus.check_text "$@"
}
