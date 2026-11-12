# P6 validation and release — first offline batch

2026-11-09, Europe/Skopje. **The bounded offline software subset is verified complete. Real classifier and full-study release remain blocked; full P6 acceptance is incomplete.** No accuracy threshold, approval, model promotion or live activation was created.

## Delivered behavior

`validation_tools/evaluation.py` scores an explicit adjudicated passage inventory against actual P4 assessment metadata and a one-to-one track/passage map. It retains missed tracks, missing assessments, unknown/review/pending/error/not-applicable outcomes and unresolved truth. Exact duplicate events count once; the highest session-wide producer revision selects each stable track's assessment. Contradictory identities, revisions, maps and provenance reject the snapshot.

Conditional metrics use explicitly eligible matched passages; end-to-end metrics retain the whole truth population. Unmatched classified tracks contribute false positives. The optional `adjudicated_empty_sessions` inventory includes reviewed zero-truth sessions without inventing passages or deriving the cohort from predictions. Undefined ratios remain null; class/stratum support and the limited observed-class mean stay explicit.

`validation_tools/readiness.py` reuses P1/P3/P4 validators, checks local artifact identity and candidate bindings, and reports missing evidence. The existing P3 protocol schema is unchanged. All nine real P6 gates remain blocked; editable local approval assertions cannot authorize a release. Completeness, adjudication, eligibility, data kind, authentic provenance and representativeness remain unverified input assertions.

The [operator guide](VALIDATION_RELEASE_TOOLS.md) documents exact inputs, bounded output, examples and exit codes: 0 for completed evaluation mechanics, 1 for invalid input/arguments/output, and 2 for valid but blocked readiness. Reports are created exclusively under project `output/vision`; existing reports are never overwritten.

## Working demonstration

Independent QA executed the actual CLI and demonstration under Python optimization (`-O`). The eight fabricated passages produced 3/8 end-to-end coverage, 3/6 eligible-matched coverage, one missed track, one mapped track without assessment, and two correct decisions among three accepted scorable classifications. A separate explicitly empty session produced zero truth passages and one false positive: precision 0, recall null, coverage null. The actual project readiness report remained blocked across P6-01 through P6-09.

[Independent demonstration](../output/vision/validation-release-2026-11-09/demo-qa-retest/demonstration.json) and its four input/report hashes were checked. A deliberately incorrect oracle was also rejected under `-O` without a success report. These results demonstrate metadata mechanics, not traffic accuracy or live performance.

Reproduce from the project root with a new output directory:

```powershell
& ./.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe -I -S -O scripts/demonstrate_validation_release.py --output output/vision/demo-validation-new
```

## Actual verification

| Suite | Applicable passing tests | Evidence |
| --- | ---: | --- |
| Final affected P6 suite: 28 evaluator + 13 readiness/CLI | 41 | `qa-retest-p6-tests.log`, `qa-retest-report.json` |
| Dataset tooling, executed earlier in this task; source unchanged | 85 | `qa-dataset-tests.log`, `qa-report.json` |
| P3 gates and metrics, executed earlier in this task; source unchanged | 14 | `qa-training-gates-metrics.log`, `qa-report.json` |
| P4 contracts/bundle, executed earlier in this task; source unchanged | 32 | `qa-p4-contract-bundle.log`, `qa-report.json` |
| **Total applicable current evidence** | **172** | **Zero failures and zero skips** |

The original 35 P6 passes are superseded by the corrected 41-test suite, not added again. This is not a single final rerun of all suites. Historical P5's 267-test result is neither rerun nor reused here. Final QA additionally passed 23 subprocess checks and 20 independent assertions. Commands and limitations are recorded in [QA retest JSON](../output/vision/validation-release-2026-11-09/qa-retest-report.json) and [readable report](../output/vision/validation-release-2026-11-09/qa-retest-report.md).

Tests ran on Windows 11 with existing CPython 3.12.13; backend and CPU-training environments supplied the relevant existing packages. No other OS/runtime was tested. No browser path is part of this CLI batch.

Independent review found and reproduced two P2 defects, which the implementation owners corrected:

- P6-R1: later dataset-validation digests could overwrite the first observation. Conflicting observations now invalidate the snapshot while preserving its first anchor. Both QA and Reviewer reproduced rejection of the original mutation scenario.
- P6-R2: sessions with zero true passages could not contribute false positives. Explicit disjoint adjudicated empty-session scope now supports them; missing, duplicate, overlapping and ambiguous declarations reject. Both QA and Reviewer exercised actual CLI behavior and scope attribution.

The [final independent review](../output/vision/validation-release-2026-11-09/review-retest-report.json) marks both findings resolved and reports no additional actionable finding in its scope. Original failure evidence remains in `review-report.json` and `review-probes.json`. Sequential digests detect ordinary consistency failures; they do not establish an atomic snapshot against a hostile concurrent filesystem writer.

## Acceptance and preservation

| Criterion | Supported result |
| --- | --- |
| Existing P3/P4 compatibility, strict inputs and truth-led accounting | Final tests, actual CLI and independent probes passed |
| Misses, abstentions, unresolved truth, extras and zero-truth sessions | Numerical oracles and independent boundary probes passed |
| Undefined metrics, scope attribution and explicit source assertions | Final tests/probes and report inspection passed |
| Fail-closed snapshot checks and safe exclusive outputs | Mutation, invalid-input, path and existing-output checks passed |
| Working behavior plus passing relevant tests | Actual optimized demonstration and 172 applicable passing tests |
| Independent review | Two supported defects corrected and independently rechecked |
| Real classifier/full-study acceptance | **Blocked; no real acceptance claim** |

The corrected eleven-file source manifest SHA-256 is `22e1e507d87b9954a90ab64454faaa96e33c87e772e830899d34fa016176ff7c`. Project Manager matched all eleven current files to both final QA and Reviewer source maps, reconciled eight generated input/report hashes across root and independent QA demonstrations, and confirmed the operator guide matches QA's recorded digest.

All 155 pre-existing files in `baseline.json` retain their recorded digests. This is the captured source/configuration baseline, not an assertion that every repository file was inventoried. Root's [acceptance record](../output/vision/validation-release-2026-11-09/acceptance.json) additionally records protected metadata unchanged, API port 8000 not listening and zero USB capture processes. The pilot manifest and permission ledger remain empty. No P6 database write/migration, dependency installation, model training, media decoding, activation or deployment was performed. No fresh project-database correctness or live-pipeline performance claim is made.

## Remaining real-release dependencies

P6-01 through P6-09 remain blocked in the actual readiness report. Approved footage/rights/review and a representative frozen split, a real trained/exported candidate, independent holdout use, rejection/calibration and clustered uncertainty, generic regression, matched integrated CPU measurements, representative live shadow/recovery and owner sign-off are outstanding. Full-study acceptance additionally requires movement/counting, calibrated speed, 72-hour recording/retention/recovery, interval/editable exports/final reporting and live-camera evidence. Saved track or assessment rows never establish traffic volumes.

Future owner decisions include taxonomy/count-unit boundaries, precision/coverage/non-inferiority/uncertainty policy, independent-test consumption and controlled shadow permission distinct from final live-use release. Example thresholds remain examples. The offline tooling required none of these policies to be invented. Historical relay-start restrictions are not asserted as a current blocker; current representative live acceptance is absent.

## Fresh full-team participation

All 18 canonical personal roles were discovered and read under `C:/Users/divan/.codex/agents`; no project `.codex/agents` directory was present. Source advisories below are distinct from implementation and executed QA.

| Role | Actual bounded contribution |
| --- | --- |
| project-manager | Scoped ownership, 18-role coordination, policy/evidence separation, final source/demo/report and 155-file preservation reconciliation; durable closeout. |
| architect | Separate offline evaluator; P3 unchanged; truth-led denominators; actual evidence gates; shadow/test-consumption/policy dependencies. |
| business-analyst | Plan-backed software subset and acceptance versus illustrative thresholds; real release dependencies; source status conflicts. |
| researcher | Read current official sklearn metrics and grouped cross-validation plus SLSA v1.2; no paid Firecrawl calls or private uploads. |
| data-analyst | Truth/match/extra reconciliation and explicit undefined precision; independently checked six-truth arithmetic oracle: coverage 3/5 conditional, 3/6 end-to-end; micro precision 2/4, recall 2/6; macro-F1 0.375. |
| data-engineer | Implemented truth-led P4 evaluator and tests; corrected explicit zero-truth session scope; final suite includes 28 evaluator tests. |
| backend-engineer | P4 strict wire contract reused unchanged; max session producer revision per exact track, duplicate/conflict handling; no API/schema/service imports in inspected dependency chain. |
| frontend-engineer | Offline metadata CLI has no client/API changes; future dashboard must separate classifier vs full-study readiness and use validated passages for volumes. |
| full-stack-developer | No client/API/store slice; evaluator outputs are assertions-bound metadata and not authenticated release evidence. |
| database-administrator | No DB operations/schema needed; historical P5 version/row/test evidence is not fresh P6 state and never a count denominator. |
| devops-engineer | Digest identity/undeployed boundaries preserved; CLI absent at inspection so exit semantics not checked; operational rollout N/A. |
| security-engineer | No consequential source finding in evaluated module/reused strict JSON+safe paths; ordinary mutation detection does not establish atomic snapshot against hostile concurrent filesystem writer. |
| tech-lead | No readiness↔evaluator interface mismatch found: P4 validated, adjudicated 1:1 maps, every candidate context bound to full bundle provenance, P3 delegated unchanged, all real P6 gates blocked. |
| ui-designer | No graphical design needed; report hierarchy separates valid metadata, verified software, classifier approval and full-study readiness. |
| ux-designer | Operator flow distinguishes malformed input, valid-but-blocked readiness and synthetic mechanics; separate input validity, population/support and actionable gates. |
| unit-tester | Strong independent eight-passage oracle; no demonstrated defect. Three scoped gap probes: classified→abstention latest revision, cross-site extra-FP isolation, predicted-only zero-truth class. |
| reviewer | Reproduced two P2 defects, then independently verified both corrections; no additional actionable findings in corrected scope. All eleven source hashes stable. |
| qa-engineer | Final 41 P6 tests plus 131 retained unchanged-component passes = 172 current applicable tests, zero failures/skips; actual CLI/demo under -O, 23 subprocess checks and 20 independent assertions. Both P2 scenarios retested. |

Project Manager owns this record and `team-status.json`; Data Engineer owned the evaluator/tests/example, while Root owned readiness/CLI/other tests/demo/operator documentation. No recursive worker delegation occurred.

The full-team, Project Manager and alignment skills were applied. Built-in web actually retrieved three public official primary sources: [scikit-learn metrics](https://scikit-learn.org/stable/modules/model_evaluation.html#confusion-matrix), [grouped cross-validation](https://scikit-learn.org/stable/modules/cross_validation.html#cross-validation-iterators-for-grouped-data), and [SLSA v1.2 artifact verification](https://slsa.dev/spec/v1.2/verifying-artifacts). Their definitions informed metric/grouping and digest-versus-authenticity distinctions; application to passage matching remains project-specific. Firecrawl tools were exposed but not invoked or connection-tested because documented billing conflicted with the no-paid scope. No private source was uploaded and no other external connector was needed.

