# Turning movement counts in Review Studio

For the eight HSR sites, follow the [ITC checks and campaign handover guide](TMC_ITC.md). It covers the TTM register, survey schedule, special weaving returns and field evidence.

A turning movement links one vehicle entering on an approach to its later exit on a permitted route. **Recount saved tracks** reads the observed vehicle positions from a completed shift. It preserves the original analysis and recording. A video with only aggregate totals or a sampled path needs a new analysis with frame geometry.

## Tracking and classification review

For a fresh local video pass, choose **Dense precision · trial** in the camera scene settings. This profile protects a clear recent vehicle match against an unrelated track. A weaker detection can extend an already confirmed motor track only when it is uniquely supported and does not duplicate a primary box. Standard profiles retain their earlier behavior. Recounting a saved shift uses its stored geometry and cannot regenerate missing class evidence. The [Studio commands](TMC_STUDIO.md) can generate same-video evidence for retained single clips.

- **Recovered crossings** have one confirmed gate and a truncated approach or departure at the other gate. Check the bracket frames, direction of motion, nearby vehicles and the gate sensitivity warning.
- **Class proposals** show the original field class, supporting views and vote history. One rule requires ten or more passenger-car votes and at least 90% support. For smaller samples a separate rule checks car votes against a minority of rider or three-wheeler votes and compares vehicle dimensions at both gates with at least ten independent car tracks. This second rule excludes recovered trips, repeated visits, unstable assignments and conflicting evidence for vans or trucks. Neither rule changes the source class. Review all conflicting votes and check the vehicle body. A reviewer decision takes precedence. A proposal remains provisional.
- **Recovery candidates** link two observed crossings for review. A source session may contain a short break in one track or a vehicle may reappear under another ID. A link requires a single compatible match at both ends, a visible permitted route and measured motion that agrees across the gap. Same-gate returns, competing paths and blind routes are excluded. Each proposal stays outside totals until you accept it. The exit fragment stays available as separate evidence. For different IDs, gaps between 1.5 and 2 seconds need at least eight observations on each side and consistent measured velocities. These candidates remain outside the count. Clipped gate warnings identify a crossing near a track endpoint.
- **Exceptions** include possible identity jumps at gates and fragmented journeys. Compare both gates, the intervening footage and neighboring tracks. A short gap with compatible measured velocity on either side may be retained. No positions are filled in. A gap longer than 500 ms still breaks the pair.

The local test library has **TMC v2 / 90s + 180s roads** and **TMC v2 / Roundabout + crossroads**. In the first copy use camera 01 and draft `e67b59` for divided-road through movements. Use camera 02 and draft `37fc6e` for the [measured lane example](../outputs/tmc-v4/lane-calibration.md). Earlier drafts remain available. Select **Reports** to open the evidence filters. These are unapproved demonstration shifts.

## Open a saved example

1. Reopen **Review Studio** after updating the local desktop build. Choose **Source → TMC pilot / 10 analyzed cameras** on the pilot workstation. Select **01 · Melbourne roundabout** or **05 · Indian crossroads**.
2. Select **Recount saved tracks → Open saved recount**. The example drafts begin with `ce5ce0` and `7099ea` respectively. Choose **Review** to inspect vehicles or **Reports** for results. Edits in a simulation stay in that copy.
3. For your own footage, select **Current workspace**, a camera and a completed shift. Operators, reviewers, leads and administrators can set up, correct and reopen TMC drafts. Viewers retain read access. Validation, freezing and export still follow the workstation permissions. For retained browser Studio runs use the [separate command](TMC_STUDIO.md).

## Set up a junction

1. On **Layout**, pause on a clear, fixed view. Choose **Turning** or **Weaving**. For each physical lane group choose **Draw gate** and click two endpoints across the lanes. Use **Suggest gates** to see likely placements from the longest continuous session. Inspect suggestions against real traffic before adding them.
2. Assign a road arm and role to each gate. Place **Entry** before the driver chooses an exit and **Exit** after the branches diverge. Keep visible track on both sides of each line. Use **Flip arrow** to match traffic. For **Both**, the arrow points into the junction. Keep adjacent lanes and opposing carriageways separate. Add as many distinct gates as the layout requires. Each permitted gate pair has one route. Larger route lists use pages.
3. Under **Permitted routes**, use **Add route** for each allowed gate pair. Give it the movement from the driver's perspective. Use distinct entry and exit gates for a U-turn on one arm. Mark unobservable routes **Blind**. A partial arc on a roundabout cannot establish the true exit. Avoid adding the same vehicle from overlapping cameras.
4. Under **Timing and perspective**, allow for travel and queueing time at the site, from 0.1 seconds through 24 hours. Verify the date, time and correction against independent records before confirming the clock. A loaded layout resets clock verification. Only use **Mark ground square** when a known road-plane square encloses the gates. Click top left and continue clockwise. Perspective correction gives no surveyed speed or distance.
5. Save a reusable layout with **Save JSON**. Enable **Test ±1% gate shifts** to flag pairs sensitive to placement. Select **Run recount**. Repeating an identical request reopens its existing result. Choose **New independent draft** for a separate review. Two recounts can run at once. Additional jobs wait in a queue. You can switch saved jobs while they run. Use **Retry recount** after a failure. After a process interruption, an orphaned running job can take five minutes to appear as failed. A failed legacy job starts a separate recount on the current engine.

## Check weaving and lane assignments

1. Use one-way entry and exit gates across visible lanes. Select **Split at lane boundary** and click where the lane stripe crosses the selected gate. Check the names, direction, permitted routes and visibility of every copied route. Create a corresponding exit gate for each lane group.
2. Use **Reports â†’ Weaving gate review**. Compare entry and exit totals separately. Every completed trip appears once on each side. Open markers can describe the same vehicle. A blind route is unmeasured.
3. With **Test Â±1% gate shifts** enabled, the sensitivity list includes crossings within 1% of a divider. A separate check in image coordinates holds a possible switch if the centers fall on opposing sides close to a divider at both sections. The test uses the central third of each detection projected along its gate. A long trailer can move a box center while the wheels stay in one lane. This check runs even with the optional sensitivity test off. Projected ground-plane layouts lack comparable image widths and use only the placement warnings.
4. Open **Check lane assignments** to examine the original frames. Check the wheels against the stripe on both sides. Use **Use gate times** to copy the observed times, then select the supported route and class before accepting. Held trips stay outside draft totals. A review decision preserves the original evidence.

## Review crossings

The engine uses observed box positions, ordered directional crossings and the same track within a continuous session. It keeps state across verified clip boundaries. A session break or observation gap longer than 500 ms breaks the pair. Entries that compete, missing crossings, identity jumps and other suspect evidence can produce exceptions. **An exception is a diagnostic record.** A single vehicle can cause several records, and a missed detection can leave none.

- Inspect **Exceptions** and **Sensitive to gate shift** first. Select a movement and use **Before** and **After** at each gate. Follow the highlighted path and check the same physical vehicle through occlusion. A route in **Reports** opens its event list.
- Under **Reports**, open **Recovery candidates**. Inspect the entry and exit frames for both IDs. Choose **Before gap** and **After gap** to see the last and first observed frames on either side of the interruption. The highlight follows each ID across clips. Check the intervening frames, including vehicles just outside the gates. **Use gate times** copies measured crossings into the correction form. **Use frame for entry** and **Use frame for exit** copy the time of a stepped video frame in the same session. Verify both before saving. The system prevents accepting both a link and its matching exit record. If the two classes differ, the proposed class stays unknown.
- Long or frequent gaps can indicate an identity switch even when boxes overlap. A trip missing at least half its frame span across three or more extended gaps goes to review.
- Confirm the route and vehicle class, give the reason and choose **Accept** or **Reject**. If needed, correct both times or use **Add missed journey**. Times are integer microseconds from the start of the continuous session, including earlier clips. Keep uncertain classes as **UNKNOWN**. Check nearby events to avoid duplicates.
- Use **Restore original** for a tracked candidate. The ledger preserves original and effective evidence with decision history. Changing a decision clears prior validation. If the source or class decisions change, refresh and recount against the new version.

## Validate and export

**Reports** includes pending movements and accepted corrections. It excludes rejects and unresolved exceptions. Read the warnings alongside the totals. Reporting uses the exit time. Without clock verification, time is elapsed and local totals and peaks are withheld. With a verified clock, Dubai quarters and hours depend on complete coverage. Each scheduled three-hour peak needs all 12 quarters across the routes and the required lead-in footage.

1. Before looking at results, assign independent observers and agree on a timing tolerance. **Download blind observer kit** supplies route, session and clip information without predicted journeys. Give observers the original footage. Have them record every permitted movement through the entire shift, including vehicles missed by tracking. Resolve differences independently.
2. Load the adjudicated **Observer reference** (up to 100,000 journeys, 64 MiB on disk and 32 MiB in the compact request) as a JSON array of the following form, using the actual identifiers from the kit. Enter the agreed tolerance in milliseconds, confirm complete coverage and select **Compare journeys**. Use an empty list only for a fully observed shift with zero traffic.

~~~json
[{"session_id":"example-session","route_id":"R001","entry_us":1350000,"exit_us":4150000,"vehicle_class":"CAR"}]
~~~

3. Check route-level misses, extras, possible wrong routes, class errors and shifts across quarters. Matching is one-to-one and requires the same session, route and both crossing times within tolerance. Review ambiguous matches on video. A partial sample cannot be submitted as complete coverage.
4. Export **Excel workbook** for the movement diagram, classes, interval tables, quality and evidence. Use **Event ledger** for the underlying JSON. **Freeze draft** preserves a revision. **Reopen for editing** makes a new draft with the previous decisions, manual entries and history. The new draft requires fresh validation. **New independent draft** instead reruns tracking geometry against the selected plan using the current TMC engine. Use this option to see new recovery suggestions in a previously analyzed recording. Pending items and warnings remain visible. Publication still requires the approved geometry, reconciled classes, verified coverage and independent sign-off.

Drafts live in `tmc.sqlite3` alongside the local field store. Use the [workstation backup procedure](DESKTOP_RECOVERY.md) to retain them. Recounts leave existing HSR submissions unchanged.

## Optional second detector check

Run [tmc-rescan.py](../scripts/tmc-rescan.py) in the backend environment from the repository root. This is a local diagnostic for cases where saved tracking misses distant vehicles. It needs the configured vision-gpu environment, the local YOLOv8m 1280 ONNX candidate in models/weights/candidates and a working CUDA provider. This example reads the divided-road simulation. Use a new output directory on each run.

~~~powershell
$python = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
& $python -B -I -S scripts/run-python.py --venv backend/.venv -- scripts/tmc-rescan.py --home data/desktop/test-runs/0963426f-c17f-46f2-99a4-4b4da78e7fd5 --camera cam01 --shift cab0e7dd-6b66-433a-8cc6-a6d7b96bdf45 --job 1b7e81f0b5c0e16d24d1bf920bfa7ee09f6d6afe2302cb969a032e44e6292242 --output output/tmc-road-comparison
~~~

- Open **review.html** locally in Edge. It contains local video paths. Keep it on the recording workstation. The player can seek across parts. Check exact frame numbers in Review Studio.
- **Second pass only** lists possible misses and false detections. **Saved draft only** lists movements the second detector did not reproduce. **Different route** marks timing matches with a different gate pair. Matched journeys use the same session and route and both times within 250 ms. In crowded traffic several vehicles can meet this timing rule.
- **comparison.csv** lists both sets of tracker IDs, session times and frames. **review.json** holds the alternate ledger. **summary.json** identifies the source, model, policy, saved job and revision. The second detector supplies no ITC classifications. It never adds to the saved counts. Use **Add missed journey** only when both gates and vehicle identity are confirmed on video.
