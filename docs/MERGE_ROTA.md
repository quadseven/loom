# Merge rota

The merge-queue SLO (loom#3861, `bus/merge_slo.py`): a repo with a green,
mergeable pull request and no merge for two hours pages the day's owner
below. The owner acts in the tick that reads the page: merge what the repo's
merge rules allow, or name in the journal, under `Stuck:`, what holds each
waiting pull request. A page is not an ask to the operator.

`python3 -m bus.merge_slo check` reads this table: one row per UTC weekday,
`| Day | owner |`. Change an owner by pull request.

| Day | Owner |
| --- | --- |
| Monday | Muse |
| Tuesday | Muse |
| Wednesday | Muse |
| Thursday | Muse |
| Friday | Muse |
| Saturday | Muse |
| Sunday | Muse |

Muse owns every day for now: it is the one brain that ticks hourly and can
merge through the brain's own merge path (docs/MUSE.md). A second brain or
lane that takes days of the week replaces those rows.

## Journal

The journal carries merges per repo per UTC day:
`python3 -m bus.merge_slo journal` prints one `- Merges <day>:` line for the
day before, every repo listed and a zero shown as `0`.
