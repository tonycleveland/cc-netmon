# CLAUDE.md

Notes for Claude Code. The project's conventions are in CONTRIBUTING.md and
apply to every contributor:

@CONTRIBUTING.md

## Working on this repo

- Explain changes in plain words: what changed, why, and what it means on a job.
- Say which changes can only be confirmed on a Pi, and don't add steps to the
  on-site job flow without saying so.
- Run `python -m pytest` and `python tools/simulate.py --check` (and the replay
  check when relevant) before calling a change done. New command-output readers
  and event rules get tests in `tests/`.
