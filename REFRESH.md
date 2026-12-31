# Refreshing `problems_v2.json`

`backend/src/data/problems_v2.json` is produced by `scripts/refresh_acd.py`.
The ladder algorithm is identical to
[i-pranav/scripts-for-ladders `ladder/index.js`](https://github.com/i-pranav/scripts-for-ladders):

- **window**: the last 16 × 31 days, split into four 4-month slices
- **user filter**: ≥ 20 rated contests in the window, ≥ 150 distinct problems
  solved (`PRACTICE`, verdict `OK`) in the window
- **slice filter**: a slice counts when `max(newRating) − first newRating ≥ 150`
- **score**: each solved problem gets 1 copy, plus `WEIGHTS[diff]` extra copies,
  where `diff = problemRating − ratingBeforeSubmission` and
  `ratingBeforeSubmission` is the last `newRating` with
  `ratingUpdateTimeSeconds ≤ submission time`, floored at 800 and rounded to
  the nearest 100:

  | diff | −300 | −200 | −100 | 0 | 100 | 200 | 300 | 400 | 500 | 600 |
  |---|---|---|---|---|---|---|---|---|---|---|
  | extra copies | 1 | 3 | 6 | 8 | 9 | 9 | 8 | 6 | 3 | 1 |

  submissions are dropped when `|diff| ≥ 700` or `diff ≤ −400`

The only structural difference from the original script is how the rating
timeline is read: instead of `user.rating` per handle, the refresh reads
`contest.ratingChanges` once per rated contest in the window (164 contests →
272,502 handles for the Dec 2026 run), then calls `user.status` only for the
handles that pass the ≥ 20-contest bar (20,022 users). That is ~20k requests
instead of ~90k, and takes ~2 h at 4 threads.

## Run

```bash
python3 scripts/refresh_acd.py \
  --out problems_refreshed.json \
  --state acd_state.json \
  --timelines acd_timelines.json \
  --threads 4
```

- Python 3.8+, standard library only.
- Checkpoints every 200 users into `--state`; re-running the same command
  resumes (the stored `now` keeps the window anchors fixed).
- `--now <unix>` pins the window anchor (default: current time);
  `--limit-users N` runs a small smoke test.
- `--timelines` caches the `contest.ratingChanges` payloads so a resume does
  not re-download them.
- `--offline` skips the network and re-emits the state file into `--out`
  (useful after editing the output formatting).
- Output: a JSON array of
  `{_id, contestId, index, name, tags, rating, frequency, __v}` — the same
  eight keys as the existing file, so the refresh is a pure data diff.
  `_id` is a deterministic `uuid5` of `contestId:index` (the current values
  are random `uuid4`s and nothing reads them); `__v` is 0, as before.
  The backend reads `contestId, index, name, tags, rating, frequency`
  (`utils/types.ts:ProblemType`); `frontend/src/utils/types.ts` declares
  `contestId: string` but the JSON has always carried numbers, unchanged here.
- Unrated problems (no `rating`) count toward the 150-problem threshold but
  are not written, as in the current dataset.
- Handles that CF reports as `not found` are recorded in `gone` and never
  retried; transient failures (`failed`) are left out of `done` and retried on
  the next resume.

## Verify a refresh

```bash
python3 - <<'EOF'
import json, collections
d = json.load(open("backend/src/data/problems_v2.json"))
req = {"contestId", "index", "name", "tags", "rating", "frequency"}
assert all(req <= set(p) <= req | {"_id", "__v"} for p in d)
assert len({(p["contestId"], p["index"]) for p in d}) == len(d)
assert all(p["rating"] % 100 == 0 and 800 <= p["rating"] <= 3500 for p in d)
assert all(p["frequency"] > 0 for p in d)
print(len(d), "problems;", dict(sorted(collections.Counter(p["rating"] for p in d).items())))
EOF
```
