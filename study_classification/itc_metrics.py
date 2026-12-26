"""Report visual agreement separately from source coverage and manual checks."""
from collections import Counter

from .itc_decision import CODES


def compare(rows, field):
    measured = [r for r in rows if r["valid_reference"]]
    result = []
    for code in CODES:
        actual = [r for r in measured if r["visual"] == code]
        called = sum(r[field] == code for r in measured)
        correct = sum(r[field] == code for r in actual)
        unassigned = sum(r[field] == "UNKNOWN" for r in actual)
        result.append(dict(code=code, reference=len(actual), correct=correct,
                           called=called, unassigned=unassigned, wrong=len(actual)-unassigned-correct,
                           recall=correct/len(actual) if actual else None,
                           precision=correct/called if called else None))
    return result


def totals(rows):
    return dict(tracks=len(rows), manual=sum(r["manual_review"] for r in rows),
                auto=sum(not r["manual_review"] for r in rows),
                model_review=sum(r["model_review"] for r in rows),
                extra_audit=sum(bool(r["audit_hold"]) for r in rows),
                class_review=sum(r["class_review"] for r in rows),
                tracking_review=sum(r["tracking_review"] for r in rows),
                tracking_only=sum(r["tracking_review"] and not r["class_review"] for r in rows),
                unknown=sum(r["prediction"]=="UNKNOWN" for r in rows),
                previous_unknown=sum(r["itc_auto"]=="UNKNOWN" for r in rows),
                assigned=sum(r["prediction"]!="UNKNOWN" for r in rows),
                repeated=sum(r["crossings"] > 1 for r in rows),
                events=sum(r["crossings"] for r in rows),
                flagged_events=sum(r["crossings"] for r in rows if r["manual_review"]))


def summarize(rows, cameras, references):
    seen = set()
    for r in rows:
        if r["id"] in seen:
            raise ValueError("Repeated ID")
        seen.add(r["id"])
        ref = references.get(r["id"], {})
        category = ref.get("visual","")
        notes = ref.get("notes","")
        switch = "switch" in notes.casefold()
        valid = category in CODES and category != "VAN" and not switch
        # Freeze model results first. A separate audit may add human checks but
        # never clear a flag or change any prediction or reference for scoring.
        r.setdefault("model_review", r["manual_review"])
        hold = ""
        if ref and not r["model_review"] and (switch or not valid or category != r["prediction"]):
            hold = "visual_identity_switch" if switch else "visual_reference_check"
            r["manual_review"] = True
            r["reviewed_output"] = "UNKNOWN"
            if switch and hold not in r["flags"]:
                r["flags"].append(hold)
                r["tracking_review"] = True
            elif not switch:
                r["class_review"] = True
            r["reason"] = hold
        r.update(visual=category, notes=notes, cohort=ref.get("cohort",""), valid_reference=valid,
                 reference_switch=switch, audit_hold=hold)
    if references.keys() - seen:
        raise ValueError("Unmatched visual reference")
    crossings = [r for r in rows if r["crossed"]]
    table = []
    for item in cameras:
        selected = [r for r in rows if r["camera"] == item["camera"]]
        table.append({**item, **totals(selected), "crossing_tracks":sum(r["crossed"] for r in selected),
                      "manual_crossing_tracks":sum(r["manual_review"] and r["crossed"] for r in selected)})
    valid = [r for r in rows if r["valid_reference"]]
    return dict(status="research", certified=False, source="Blinded AI visual comparison" if references else "No reference",
                tracks=len(rows), crossing_tracks=len(crossings), events=sum(r["crossings"] for r in rows),
                counts=totals(rows), crossing_counts=totals(crossings),
                frames=sum(c["frames"] for c in cameras), cameras=table, sampled=len(references),
                switches=sum(r["reference_switch"] for r in rows),
                scoreable=len(valid), excluded=len(references)-len(valid),
                per_class=compare(rows,"prediction") if references else [],
                previous=compare(rows,"itc_auto") if references else [],
                automatic=compare(rows,"reviewed_output") if references else [],
                by_cohort={c:compare([r for r in rows if r["cohort"] == c],"prediction")
                           for c in sorted({r["cohort"] for r in rows if r["cohort"]})},
                class_counts=dict(Counter(r["prediction"] for r in rows)),
                cleared_counts=dict(Counter(r["reviewed_output"] for r in rows)),
                reasons=dict(Counter(r["reason"] for r in rows if r["class_review"])),
                sample_composition=dict(Counter(r["visual"] for r in rows if r["visual"])),
                van_like=[sum(r["prediction"] == "VAN" for r in rows
                              if r["visual"] == "VAN_LIKE" and not r["reference_switch"]),
                          sum(r["visual"] == "VAN_LIKE" and not r["reference_switch"] for r in rows)])
