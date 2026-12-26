# Offline TMC drafts from retained Studio analyses

For a completed browser Studio run, use [tmc-studio.py](../scripts/tmc-studio.py) from the project root. The command verifies the run directory, terminal receipts, retained MP4 and original worker trace. It reads source presentation times and observed motor boxes, including tentative evidence for later confirmed identities. It never runs a detector, updates the project database or changes the recording.

## Recount a recording

~~~powershell
$py = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
$backend = @('-B','-I','-S','scripts/run-python.py','--venv','backend/.venv','--')
$run = 'data/studio/runs/91e405ca-7a97-4185-9691-0430c6aa0cf8'
$plan = 'outputs/tmc-implementation/review/night-pilot.json'
& $py @backend scripts/tmc-studio.py --run $run --plan $plan --output output/recount-night --sensitivity
~~~

Use the original run directory with its full run ID and a new output directory outside it. The example plan applies to the demonstration fork only. Use a native desktop TMC gate plan or a Studio measurements JSON object containing **turns**. In Studio plans the approach keys identify gates, approach labels identify road arms and routes receive sequential IDs. Lines and speed sections are ignored. Retain the normalized plan in the resulting ledger when comparing runs. Optional `--sensitivity` tests two extra placements, shifting gates one percent in each direction.

- **tmc-draft.xlsx** contains the permitted movement diagram, classified candidate totals, time intervals, coverage warnings and event ledger.
- **ledger.json** includes exact gate times in session microseconds, bracketing frame IDs, sampled paths, suggestions and exceptions.
- **metrics.json** contains the same run identity, source digests, plan, quality counters and summary without the event list.

The adapter checks retained receipts and file digests locally. It cannot establish the independent integrity of the Studio database, reconcile reviewed classes or verify an actual survey clock. **Every result is a draft.** Classes remain UNKNOWN unless matching field evidence is supplied. All times are elapsed from the recording start, regardless of the supplied plan's clock settings. Local interval totals and peak hours remain blank. A recording with no original trace digest, missing frames, a discontinuous clock or incomplete final receipts needs a separate analysis.

## Add vehicle proposals from the same video

Run the field worker once on the retained MP4 using its vision environment. Then replay the original Studio observations with the same plan and supply the new field directory. The second command uses the backend environment. Both commands require new output directories. If you already have a complete single-clip field result for this MP4, use that directory as `$field` and run only the second command.

~~~powershell
$vision = @('-B','-I','-S','scripts/run-python.py','--venv','vision-openvino/.venv','--')
$field = 'output/night-field'
& $py @vision scripts/tmc-field-evidence.py --run $run --output $field
& $py @backend scripts/tmc-studio.py --run $run --plan $plan --field-evidence $field --output output/night-classified --sensitivity
~~~

The replay checks the retained media digest and frame count against `complete.json`, then compares every field presentation timestamp to the Studio trace within one microsecond. It checks track geometry, observation counts, the detector and UVH model identifiers, the worker version and its policy, and recalculates the detailed class from the saved votes. It accepts a single complete dense-precision worker session. A second clip, a different input or inconsistent evidence stops the replay.

For each confirmed Studio observation, the replay looks for one field box with intersection-over-union of at least 0.60. A competing overlap of 0.40 or more in either direction disqualifies the pair. A class requires the same field identity near both gates, at least three matching frames, matches on at least 75% of confirmed journey observations and agreement between the two detector labels and the independent UVH views. A field identity shared by different Studio tracks on their journeys cannot supply a proposal. Only CAR, MC or BUS can pass. Missing, contested and unsupported classifications stay UNKNOWN. The movement times, routes and Studio track IDs remain unchanged.

The additional `studio_uvh_consensus_v1` car proposal requires a single visit, one field identity near both gates, at least five matching frames and at least 90% overlap in confirmed observations. The field track must pass the strong passenger-car vote rule. Competing identities, weak endpoint support or incompatible classes prevent the transfer. No votes are pooled across trackers. The [comparison](../outputs/tmc-v4/README.md) separates matched Studio traces from new field inference.

Review `class_proposal`, `class_native_votes`, `class_field_track`, `class_matched_frames` and `class_observed_frames` in the event ledger. `metrics.json` records both field file fingerprints under `source.field_evidence`. The replay checks `result_sha256` against `000.json` when the worker supplies it. Older results without that digest are marked `result_digest_in_manifest=false`. These local checks cannot independently attest who created the files or whether the vehicle decisions are correct. Every proposal remains pending review.

## Compare a complete independent observation

Have reviewers label every permitted route without seeing the model results. Save one JSON array with one item per verified physical journey. Use the exact session and route IDs, integer microseconds at both gates and the agreed ITC vehicle class or UNKNOWN. An empty list means the entire recording was observed with zero movements.

~~~json
[{"session_id":"replace-with-studio-session","route_id":"R001","entry_us":1500000,"exit_us":3800000,"vehicle_class":"CAR"}]
~~~

After resolving observer disagreements, add the reference, the complete-coverage declaration and a pre-agreed integer tolerance in milliseconds to the recount command. The example tolerance is illustrative.

~~~powershell
& $py @backend scripts/tmc-studio.py --run $run --plan $plan --output output/recount-checked --reference observer.json --fully-reviewed --tolerance-ms 250
& $py @backend scripts/tests/test_tmc_studio.py -v
~~~

Matching is one-to-one within a session. A match requires the same route and both gate times within tolerance. Wrong routes contribute a miss and an extra. An UNKNOWN class remains unresolved. Comparison on confirmed tracker output alone cannot establish missed-vehicle recall.
