"""Estimate a fixed clock correction for each field camera from common marker observations.

Usage: python scripts/hsr-calibrate.py markers.csv

CSV example (add one row per camera for each of the same three or more timed events):

camera_id,marker_id,recorder_at,reference_at,uncertainty_ms
cam01,A,2026-01-07T06:00:00.080+04:00,2026-01-07T06:00:00+04:00,40
cam01,B,2026-01-07T07:00:00.082+04:00,2026-01-07T07:00:00+04:00,40
cam01,C,2026-01-07T08:00:00.083+04:00,2026-01-07T08:00:00+04:00,40

Use the recorder timeline actually used by the field worker and a trusted reference.
Include the total timestamp, reference and frame-selection uncertainty in each row.
Inspect the JSON on stdout before copying camera_settings into a new survey config.
Never apply the correction to the media itself. This tool does not change files.
"""

import argparse
import csv
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from statistics import median


FIELDS = ("camera_id", "marker_id", "recorder_at", "reference_at", "uncertainty_ms")
DAY_MS = 86_400_000


def _instant(text):
    if not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", text
    ):
        raise ValueError("use timezone-aware ISO timestamps with seconds and at most 6 fractional digits")
    return datetime.fromisoformat(text).astimezone(timezone.utc)


def _estimate(samples):
    ordered = sorted(samples.items(), key=lambda item: item[1][1])
    if len(ordered) < 3:
        raise ValueError("Use at least three distinct sync markers per camera")
    offsets = []
    previous_recorder = previous_reference = None
    for marker, (recorder, reference, uncertainty) in ordered:
        if previous_recorder and (recorder <= previous_recorder or reference <= previous_reference):
            raise ValueError("Repeated or non-monotonic marker instants. Check for clock jumps")
        previous_recorder, previous_reference = recorder, reference
        delta = reference - recorder
        offset = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
        if abs(offset) > DAY_MS * 1000:
            raise ValueError("Clock offset exceeds one day. Check dates and time zones")
        offsets.append(offset)
    correction = round(median(offsets) / 1000)
    residuals = []
    bound = 0
    for (marker, (recorder, reference, uncertainty)), offset in zip(ordered, offsets, strict=True):
        # Positive residual means the corrected recorder is later than the marker.
        error = correction * 1000 - offset
        bound = max(bound, (abs(error) + 999) // 1000 + uncertainty)
        residuals.append(
            dict(
                marker_id=marker,
                recorder_at=recorder.isoformat(),
                reference_at=reference.isoformat(),
                uncertainty_ms=uncertainty,
                residual_us=error,
            )
        )
    if bound > DAY_MS:
        raise ValueError("Residual uncertainty exceeds camera limits")
    evidence = sha256(json.dumps(residuals, sort_keys=True).encode()).hexdigest()
    return dict(
        camera_settings=dict(
            clock_offset_ms=correction,
            sync_uncertainty_ms=bound,
            sync_checked_at=previous_reference.isoformat(),
            calibration_id=f"sync-{evidence[:24]}",
        ),
        residuals=residuals,
        evidence_sha256=evidence,
    )


def calibrate(stream):
    rows = csv.reader(stream, strict=True)
    if tuple(next(rows, ())) != FIELDS:
        raise ValueError("Expected CSV columns " + ",".join(FIELDS))
    cameras, markers = {}, {}
    for row in rows:
        try:
            camera, marker, recorded, reference, uncertainty = row
            if not re.fullmatch(r"cam(?:0[1-9]|1[0-9]|2[0-2])", camera) or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", marker
            ):
                raise ValueError("invalid camera or marker ID")
            if not re.fullmatch(r"[0-9]{1,8}", uncertainty) or int(uncertainty) > DAY_MS:
                raise ValueError("uncertainty must be a nonnegative integer in milliseconds")
            observed, actual = _instant(recorded), _instant(reference)
            if markers.setdefault(marker, actual) != actual:
                raise ValueError("a shared marker has conflicting reference timestamps")
            samples = cameras.setdefault(camera, {})
            if marker in samples:
                raise ValueError("duplicate camera marker")
            samples[marker] = (observed, actual, int(uncertainty))
        except (ValueError, OverflowError) as error:
            raise ValueError(f"CSV line {rows.line_num}: {error}") from error
    if not cameras:
        raise ValueError("No sync observations")
    if any(samples.keys() != markers.keys() for samples in cameras.values()):
        raise ValueError("Every camera must observe the same marker IDs")
    return dict(
        method="Median reference minus recorder offset rounded to milliseconds",
        uncertainty="Maximum observed absolute residual plus that marker's uncertainty, rounded up",
        limitation="Applies to the sampled period. Recheck after drift, restart or clock adjustment.",
        cameras={cid: _estimate(samples) for cid, samples in sorted(cameras.items())},
    )


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("samples", metavar="markers.csv")
    args = parser.parse_args()
    try:
        with open(args.samples, encoding="utf-8-sig", newline="") as source:
            result = calibrate(source)
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
