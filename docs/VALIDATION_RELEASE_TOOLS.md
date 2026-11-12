# Validation and release tools — first offline batch

2026-11-09. Offline evaluation mechanics and preliminary readiness inspection
are implemented. **No classifier or full study release is approved.** The
camera remains stopped; the detector, tracker and CPU runtime are unchanged.
No installation, model training, database migration or activation is required.

## How the parts connect

Think of validation as reconciling an attendance register: checking only people
who reached the front desk misses everyone who never arrived. The passage
inventory is the register, tracks are arrivals, and assessments are decisions.
This is an illustration; actual input requires explicitly reviewed matches.

1. Ground truth lists every physical passage, class or unresolved label,
   site/session, and declared classifier-input eligibility.
2. An adjudicated one-to-one map identifies the camera/session/source track.
   No map means a missed track; a mapped track without an assessment remains
   `missing_assessment`. No automatic identity matching is performed.
3. Existing P4 messages are validated and exact duplicates deduplicated. The
   highest source revision selects each track result. Changed payloads, revision
   conflicts or ambiguous maps reject the entire input.
4. Classifications, unknown/review/pending/error and not-applicable outcomes
   remain distinct. A bicycle-labelled scooter with true class MC remains an
   end-to-end miss. Unmatched classified tracks add false positives.
5. The readiness inspector checks P1/P3/P4 artifact consistency, then records
   missing P6 evidence. It never publishes a model pointer or changes flags.

## Working demonstration and commands

From `C:\Al Ain Traffic Data Collection`, choose a new report directory:

```powershell
$python = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
& $python -I -S scripts/run-python.py --venv backend/.venv -- scripts/demonstrate_validation_release.py --output output/vision/demo-validation-01
```

The script checks numerical oracles, writes full reports and a hashed
demonstration summary, and never overwrites existing reports. Its checks remain
active under Python optimization. The eight fabricated passages demonstrate:

| Item | Synthetic expected result |
| --- | ---: |
| Ground-truth passages / matches | 8 / 7 |
| Missed track / mapped track without assessment | 1 / 1 |
| Extra assessment tracks / extra classified track | 2 / 1 |
| Input events / unique events / latest track results | 10 / 9 / 8 |
| Accepted classifications / correct scorable decisions | 3 / 2 |
| All-passage coverage | 3/8 = 37.5% |
| Eligible-matched coverage | 3/6 = 50% |
| Unresolved truth | 1, preserved as unscorable |
| Classifier and full-study release | Both blocked |

These are arithmetic checks, not real traffic accuracy or live FPS.
An additional all-empty-session demonstration produces one false positive with
precision 0 and undefined recall/coverage, proving zero passages do not yield
manufactured perfect scores. Its explicit synthetic scope/input is also saved.

```powershell
& $python -I -S scripts/run-python.py --venv backend/.venv -- scripts/validate_release.py evaluate --input config/validation/passage-evaluation.example.json --output output/vision/passages-01.json
& $python -I -S scripts/run-python.py --venv backend/.venv -- scripts/validate_release.py readiness --request config/validation/release-request.example.json --output output/vision/readiness-01.json
```

Without `--output`, stdout contains the complete JSON. With it, a new full
report is written exclusively under project `output/vision`; stdout is a short
summary. Exit **0** means evaluation mechanics completed, **1** means invalid
arguments/input, unsafe paths, changed evidence or unavailable exclusive output,
and **2** means valid-but-blocked readiness. None authorizes a release.

The release request points at the current empty pilot and an identity-aligned,
unapproved P3-format draft protocol. Targets and approval fields remain null.

## Metric and integrity boundaries

The fabricated evaluation example defines the exact version-1 JSON shape.
Inputs are limited to 2 MiB, arrays to 10,000 rows, and each site/session or
appearance dimension to 64 values. Excess input, duplicate JSON keys and
non-finite numbers are rejected, never silently truncated. No images are decoded.

For a reviewed camera session with **zero vehicle passages**, use the optional
`adjudicated_empty_sessions` array. Each record contains `site_id`,
`capture_session_id`, canonical `camera_id` and `session_id`, and
`adjudicated: true`. These sessions must be disjoint from sessions containing
truth passages. This is an explicit local assertion of an empty inventory;
predictions cannot invent the evaluated cohort. Classified extras from such a
session count as false positives, including in site/session reports. An all-empty
evaluation has undefined recall and coverage, rather than manufactured zero
passages or perfect scores. A cohort with no passages and no declared empty
session is invalid.

Conditional metrics use explicitly eligible **matched** passages, including
missing assessments. End-to-end metrics use every ground-truth passage. Eligible
but unmatched truth remains visible in the latter denominator. Eligibility is
not inferred from confidence or successful crop admission.

Class recall includes abstentions and misses; end-to-end precision includes
unmatched classified false positives. Unresolved truth remains in coverage and
accounting but cannot establish class correctness. Undefined ratios are null.
Four-class macro-F1 is null when a class has neither support nor predictions;
the separately named observed-class mean is not a replacement acceptance result.
Expanded confusion output includes abstentions, misses and unresolved truth.

Extra predictions have known site/session scope, but no reviewed appearance
stratum. Appearance-stratum metrics therefore exclude those extras and say so.
Cluster confidence intervals and calibration are not computed in this batch;
P3 Wilson intervals do not substitute for P6 clustered uncertainty. Ground-truth
completeness, adjudication, eligibility and `data_kind` remain local assertions.

Every supplied evaluation context must match a bundle's full candidate provenance
before it can be treated as locally bound metadata. Hashes establish byte
consistency, not authentic origin, approval or representativeness. Sequential
checks detect ordinary mutation, not a hostile writer's atomic-snapshot attack.

## Remaining release work

This preliminary inspector cannot mark full P6 gates passed, even if someone
edits local approval booleans. Owner-approved taxonomy/passage definitions,
precision/coverage/uncertainty and runtime criteria, reviewed representative data,
independently managed holdout use, real classifier/rejection validation,
generic detection/tracking regression, matched CPU measurements and live shadow
acceptance still need their own evidence. Owner sign-off remains separate.

Full-study readiness additionally needs movement/counting, calibrated speed,
recording, exports and operational/live acceptance. Human-review writes and UI
are also unfinished P5 work. Historical relay restrictions are not proof of a
current failure; no live operation was requested or performed here. Controlled
shadow authorization and eventual sealed-test opening remain separate decisions.

See the [actual implementation and verification evidence](VALIDATION_RELEASE_IMPLEMENTATION_2026_11_09.md).
