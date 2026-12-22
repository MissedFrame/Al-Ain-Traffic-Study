# HSR weaving origin and destination review

Use this guide with [HSR survey setup](HSR_SURVEY.md) for the two E311/E75 weaving sites, `F09-TMC-1` and `F09-TMC-2`. The workbook and matching CSVs keep tracked trips, independent counts and evidence gaps separate. All exports remain provisional.

## Plan the view

1. Check the approved site layout and identify each physically possible entry and exit. A typical layout has mainline and ramp entries and through and off-ramp exits. Confirm the actual movements for each site. Photograph and log any blind sections.
2. In the matching camera’s `movement` settings, choose `weaving`. Assign an entry gate to each origin and an exit gate to each destination. Use unique names and measure each directed line on that camera's own view. Set the gate roles and entry directions. Where only certain connections exist, enumerate them in `routes`. When routes are omitted, all distinct role-compatible pairs are assumed.
3. Check each legal connection with actual passages in both light and heavy traffic. Ensure tracks stay visible between gates. Tune `max_travel_seconds` to include queued journeys. Confirm the calibration ID and measured clock correction and uncertainty. A two-gate rehearsal can test counts but cannot demonstrate a split between destinations.
4. Confirm both peak-day schedules in Dubai time. The normal plan has 72 exit quarters per weaving site over Tuesday and Wednesday. A two-entry, two-exit layout at both sites gives 288 origin quarters and 576 route cells when all four connections are possible at each location. A pilot uses its own dates and durations.

An automated trip requires an allowed entry followed by an allowed exit on the same track within one camera session. The pairing engine abandons an open path after an observation gap longer than 0.5 seconds. Parallel cameras do not exchange identities. Do not sum two overlapping views as if they contained different vehicles. Where an entire route cannot be seen, record separate verified counts or declare the path blind.

## Supply an independent check

Collect the count before inspecting the automated total. Use the same gate names, corrected Dubai exit time, survey interval and vehicle inclusion rules. Keep the signed source sheet or other evidence in the local project records. Use an evidence ID with no credentials or personal details. The export contains the ID and reviewer name. It cannot verify that source or establish reviewer independence.

After capture, disarm the schedule and preserve the original plan. Add `od_review` to the top level of the project's `hsr.json` and re-export. A changed plan can invalidate the armed schedule. Keep the prior plan and output ZIP for the audit trail. The example below assumes the exact gate names shown, a scheduled quarter on 12 January 2027, and a second count from an independent source for the obscured exit.

```json
{
  "od_review": [
    {
      "location_id": "F09-TMC-1",
      "start_local": "2027-01-12T06:00:00+04:00",
      "origin": "Main",
      "destination": "Through",
      "count": 30,
      "method": "manual",
      "reviewer": "QA2",
      "reference": "Sheet17-row03"
    },
    {
      "location_id": "F09-TMC-1",
      "start_local": "2027-01-12T06:00:00+04:00",
      "origin": "Main",
      "destination": "Off",
      "count": 10,
      "method": "independent",
      "reviewer": "QA2",
      "reference": "SurveyB-row04",
      "blind": true
    }
  ]
}
```

- Supply one entry per site, exit quarter, origin and destination. Identify the method as `manual` for a human tally or `independent` for a separate count. Include a reviewer and evidence reference. Duplicate keys, unplanned routes and out-of-schedule checks are rejected.
- Enter a whole count for the entire quarter. Use zero only for an observed zero. If an obscured route cannot be independently counted, set `"blind": true` and `"count": null`. Repeat the declaration for **every affected quarter**. An omitted entry means there is no review for that cell. It does not declare that a route is blind.
- A complete independent count can support an independent distribution even when the video has gaps. The example produces 75% through and 25% off-ramp for the manual and independent observations together. Tracked shares stay blank for this origin because the off-ramp is obscured. The two sources are never added to the automated count.

## Read the handover

| Sheet or CSV | What to verify |
| --- | --- |
| OD | Check observed totals, class counts including UNKNOWN, coverage and the tracked origin share for each route. A blind cell with no tracked trips is missing. A blind cell with some tracked trips is partial. |
| OD matrix | Read across each site, exit quarter and origin. Each destination has tracked and reference counts and percentages. Blank destinations can also indicate a connection outside that origin's plan. Check the route register and OD comparison for the distinction. |
| OD comparison | Check the route, coverage, reviewer, evidence ID, blind declaration, class conflicts, count difference and percentage-point difference. Differences are tracked minus reference. A blank difference means comparison was unavailable. |
| OD diagnostics | Review gate and timing exceptions, number of comparable cells, disputed cells and sum of absolute count differences. Gate counters describe the relevant tracker sessions and can include capture margins. Categories overlap and cannot be summed to derive a number of lost vehicles. |
| quality.json | Read `od` for totals across sites and `issues.od_*` for flagged conditions. The manifest includes this summary and file hashes. |

The exit instant assigns a trip to a half-open quarter. A 06:15:00 departure belongs to the 06:15 quarter. Timing uncertainty spanning a boundary suppresses tracked shares and comparisons for the affected origin in both potentially affected scheduled quarters. The calculation uses the event's clock uncertainty when recorded and falls back to the site value for earlier records. The raw event remains in its nominal interval. A just-outside departure remains excluded from survey totals even if its uncertainty affects an adjacent scheduled quarter.

A tracked share uses all completed trips from that origin in the same quarter, including vehicles of unknown class. It requires a calibrated, fully covered group with at least two distinct planned destinations, a positive denominator, unambiguous timing and no unresolved gates at the site. A reference share requires a count for every planned destination and a positive denominator. Single-exit groups do not show a distribution. A count difference can still be computed for an individually covered and timed route with a reference, even when another destination lacks coverage.

Class conflicts remain visible in the diagnostic totals after a reviewer assigns a class. The unresolved counter includes conflicting movements with no manual class or a manual UNKNOWN. Review these against the original footage. A class conflict by itself does not invalidate an observed trip.

If `site_unresolved_gates` appears, the exporter withholds tracked percentages and percentage-point differences for every origin and quarter at that site. The gate diagnostics cannot isolate the affected trips. Complete time coverage can still appear alongside this warning. Observed counts, eligible count differences and independent reference shares remain available for investigation. Adding a manual reference alone cannot clear the warning.

Inspect unmatched entries and exits, ambiguous crossings, pending or expired paths, unmapped routes, wrong directions and gaps. Unmatched paths have no assumed destination. Use `raw/video-events.ndjson`, `handover/gates.ndjson`, `handover/segments.ndjson`, `handover/coverage.json`, the camera calibration and the original footage to reconcile discrepancies. Matching totals alone cannot establish tracking accuracy or identity continuity. Resolve disputes with the reviewer and preserve the evidence before submission.
