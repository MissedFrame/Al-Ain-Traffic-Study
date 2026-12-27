# 0005: Name the vehicle type of field crossings with the zero-shot classifier, beside the field class

Status: proposed, 27 December 2026. The code and its unit tests exist; the section "Measured" says what has been run on real footage. Nothing here is switched on in Review Studio.

## Decision

The automatic field review (`study_classification/field_automatic.py`, policy `automatic_recording_v3`) stays the only authority for what crossed the counting line. The zero-shot classifier of [record 0003](0003-zero-shot-recording-classifier.md) is run afterwards on the crossings that review counted, and its answer is written beside the field class, never in place of it.

`scripts/field-zero-shot.py` takes the original video, a finished run folder (`primary.json`, `frames.gz`, `final.json`) and a new output path. `study_classification/field_zero_shot.py` copies every event of `final.json` whole and adds one block, `zero_shot`, holding the capture class, the study class, the reason, the views that were scored (frame, box, crop bounds, a SHA-256 of the crop's pixels and the per-class scores) and an `agreement` value. The output also holds totals: crossings per capture class, a table of the field class against the zero-shot class and one against the capture class, the agreement values counted, and how many crossings the field review left `UNKNOWN` that the zero-shot classifier names. The model, the prompt digest and the policy are recorded the way the recording receipt records them, with the digests of `primary.json` and `final.json`.

The run is refused when the video's SHA-256, the session, the SHA-256 of the frame trace or the SHA-256 of `primary.json` differ from what `final.json` and `primary.json` record, when the frame counts differ, or when the review's counts do not add up to its events. The field run is only read.

## How a crossing gets its class

A counted crossing names a track. Its pictures are the confirmed observations of that track in the frame trace; a tentative observation is never used. Where the review joined two first-pass tracks (`links`), the later track's observations are added to the earlier one's, which is how the review itself reads the pair, and the crossing is read from both. Rejected crossings (`rejected`) are not read at all.

From those observations the views are chosen by `zero_shot_policy.choose_views`, the same rule the recording classifier applies to its own tracks: one part per 200 ms of the track's life, five at most, the best observation of each part by clearance from the picture edge, then by size up to 48 pixels, then by being earlier. The crop margin, the scorer, the batching (`recording_zero_shot.CropVotes`) and the decision (`zero_shot_policy.decide`) are used unchanged, and a unit test holds the chosen views, crop bounds and box sizes equal to those of the recording classifier's own code on random tracks. A track is decided once; when it crosses twice both crossings carry that decision.

The review can add a crossing that no first-pass track made: the gate recovery, the line recovery and the vertical-gate review find it with their own detector near the line and give it a new track number. Each such crossing has a record with the action `added` under `evidence` or `line_evidence`, and that record keeps the detections it rests on as `support` rows of frame, score, class and box. `vision/field_recording.py` turns the same rows into the geometry Review Studio draws. The zero-shot classifier reads those boxes as the crossing's observations, timed by the frame trace. Every code path that adds a crossing writes support rows, so in practice every added crossing is scored; a crossing with neither a track in the trace nor a support box is marked `not_classified` with the reason `no_track_and_no_support_boxes` and counted in its own column.

The two answers are compared in the field review's codes. The zero-shot answer in those codes (`field_equivalent_class`) is its study class, with one exception: a track the policy names with its three-wheeler capture class, which the four study classes leave undecided, counts as `3W`, the review's own code for it. The study class, capture class and reason are written as the policy gave them. `agreement` is `same` or `different` when both name a class, `theirs_unknown` when only the zero-shot classifier names one, `ours_unknown` when only the field review does, `both_unknown` when neither does, and `not_classified` when nothing was scored. Under a policy that has no three-wheeler class, as `zero_shot_track_v3` had none, a field three-wheeler is `theirs_three_wheeler` whatever the zero-shot answer, because the two cannot be compared. The capture classes, the three-wheeler class and the policy are read from the taxonomy and the policy module at run time, so a new class or a new policy ID needs no change here.

## Why at the event and not in one pipeline

The two halves are good at different things and were measured separately. The field review's strength is the count: it rejects repeated crossings, joins broken tracks and recovers crossings the tracker missed, and its class is one of five coarse codes with `UNKNOWN` wherever its evidence is thin. The zero-shot classifier does not count anything; it names one of twelve capture classes for a set of crops, which is what the client's class lists need ([record 0001](0001-fine-grained-vehicle-capture-classes.md)) and what five codes cannot be regrouped into. A crossing is the one object both have: the review decides that it exists, and its track and frame trace are enough to cut the crops.

Inside the review a class is not only a label, it is evidence for the count. The continuity pass joins two tracks only when their classes are compatible, the duplicate filter compares classes before it drops a crossing, the approach scan is switched on by the share of light vehicles, and every stage preserves the classes decided before it and fails its own checks when one changes. Feeding the zero-shot class into that chain would change which crossings are counted, so the counts would no longer be the ones the review's author measured, and a fault in either half could not be told from a fault in the other.

Keeping both classes on the same event makes the disagreement visible. Neither class has been scored against human labels on these recordings, so a crossing where the two differ is the cheapest place to look, and a merged result would have hidden which half said what.

The two halves also run in different environments, the review in the OpenVINO and UVH-26 runtimes and the classifier in the Torch runtime of record 0003. Three files and the video are the narrowest interface between them, and every one of the four is tied to the others by a digest the review already writes.

## Measured

Unit tests with a stand-in scorer and a synthetic run cover the view choice against the recording classifier, linked tracks, rejected crossings, the refusals, the agreement values and added crossings with and without support boxes. They pass in the vision environment and in the backend environment.

Four finished field runs were scored on 27 December 2026 with policy `zero_shot_track_v4` on a GTX 1650 Ti. Nobody has labelled these crossings, so the figures say how often the two halves agree and nothing about which is right.

| Clip, review mode | Crossings | From tracks | Added | Same | Different | Only zero-shot names | Only review names | Neither |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `8yP1gjg4b2w` highway, standard | 33 | 33 | 0 | 33 | 0 | 0 | 0 | 0 |
| `JeRUf39Ww_g` Indian junction in time-lapse, riders | 545 | 144 | 401 | 455 | 35 | 31 | 23 | 1 |
| `iNw_vwC0o-s` road from above, aerial | 72 | 72 | 0 | 61 | 3 | 8 | 0 | 0 |
| `qNK0MmYodLg` Indian junction, dense | 953 | 412 | 541 | 883 | 45 | 18 | 7 | 0 |
| All four | 1,603 | 661 | 942 | 1,432 | 83 | 57 | 30 | 1 |

The two halves agree on 1,432 of 1,603 crossings (89.3%). Of the 58 crossings the field review left `UNKNOWN` the zero-shot classifier names 57. It leaves 30 crossings without a class that the review calls motorcycles, every one with the reason `background_beats_vehicle`. No crossing was without boxes, so none is `not_classified`. The review rejected 9 crossings on these clips and linked 20 pairs of tracks; 9 counted crossings are read over a linked pair.

All four runs together, field class in rows and the zero-shot answer in field codes in columns:

| Field class | LV | MV | HV | MC | 3W | UNKNOWN |
| --- | --- | --- | --- | --- | --- | --- |
| LV | 420 | 8 | 1 | 3 | 2 | 0 |
| MV | 5 | 15 | 11 | 0 | 7 | 0 |
| HV | 1 | 11 | 12 | 0 | 0 | 0 |
| MC | 18 | 0 | 3 | 832 | 1 | 30 |
| 3W | 8 | 0 | 4 | 0 | 153 | 0 |
| UNKNOWN | 28 | 7 | 3 | 11 | 8 | 1 |

Light vehicles, motorcycles and three-wheelers agree on 420 of 434, 832 of 884 and 153 of 165. Medium and heavy do not: of the review's 38 medium vehicles 15 are medium here and of its 24 heavy vehicles 12 are heavy. In capture classes the review's medium vehicles on the dense clip are 10 `VAN`, 10 `RIGID_TRUCK_AXLES_NOT_VISIBLE`, 7 `THREE_WHEELER`, 3 `PICKUP`, 1 `BUS` and 1 `CAR`, and its heavy vehicles on the two junction clips are 11 `MINIBUS`, 7 `BUS`, 4 rigid trucks, 1 articulated truck and 1 `CAR`. Much of that is where the line between medium and heavy is drawn, which is a mapping question and not a question of what the vehicle is.

On the time-lapse clip an added crossing has one or two views, because its support boxes span less than half a second, and there the two agree on 346 of 401 added crossings against 109 of 144 tracked ones, where 23 of the review's 24 unknowns get a name. On the dense clip an added crossing has four or five views and the two agree on 518 of 541, against 365 of 412 tracked.

Claude looked at the crops of the 35 disagreements on the time-lapse clip and of 35 crossings there that only one half names. That reading is not a label. The motorcycles the zero-shot classifier calls a car are riders beside or in front of a car in the same crop, most of them on added crossings with a single blurred view, and there the review looks right. The review's heavy vehicles that are `MINIBUS` are minibuses. Two jeeps the review left unknown are called three-wheelers.

The model takes 22 to 24 seconds to load. Decoding and scoring took 8 seconds for the 47-second highway clip (165 views), 55 seconds for the time-lapse clip (1,198 views) and 205 seconds for the 305-second dense clip (4,714 views).

## Trade-offs

A track gets one answer from its whole life, not from the moment it crosses. A track the tracker moved from one vehicle to another gets one class for both, and a track that crosses twice gets the same class twice even if the second crossing is another vehicle under a reused number. The review rejects some of those crossings and keeps others. Views far from the line, where the vehicle is small, take part like any other.

An added crossing is read only from the detections the recovery kept within about a second of the line, made by a different detector on a crop of the picture, and some of them are riders half hidden by a car. The view rule was never measured on such boxes, so the class of an added crossing is weaker evidence than the class of a tracked one. The output says which is which (`observations_from`).

`same` is agreement, not accuracy: both halves can be wrong the same way, and a zero-shot class on a crossing the review left unknown has nothing to be checked against.

The video is decoded once more from start to end, because the frame trace numbers frames by decoding order and the count has to be verified. On a long recording that costs more than the scoring.

The bridge calls `recording_zero_shot._scorer`, a private function, so that the loaded model is checked exactly as the recording classifier checks it. Renaming it breaks the bridge loudly, in its tests.

## Alternatives rejected

Giving the zero-shot class to the review as one more vote was rejected for the reason above: the review uses classes to decide what to count.

Writing the zero-shot class into `final.json` or `result.json` in place of the field class would make `vision/field_recording.py` refuse the result ("Contradictory crossing labels", "Invalid automatic counters") and would put twelve classes into exports and a Review Studio that know six codes.

Running the recording pipeline of record 0003 on the same video and matching its tracks to the review's crossings by time and position needs a second tracker and a matching rule with its own errors. The review's trace already holds the boxes of the vehicle it counted.

Scoring the crops the review saves under `review/views` was rejected because they are chosen by another rule (largest and least covered), cut with a 5% margin and scaled to 512 pixels, and only batch runs keep them. The accuracy figures of record 0003 belong to its own views and its own 15% margin.

Choosing views near the crossing only, as the review's passage stage does within 1.5 seconds, might suit crossings better than whole tracks. It is a different rule from the measured one and stays an open question until labelled crossings exist.

Classifying every track of the trace, crossing or not, costs several times the scoring for vehicles no table counts.

## Open questions

Which class is reported when the two differ, and whether a zero-shot class may fill a crossing the review left `UNKNOWN`. Both need crossings labelled by a person; the owner decides.

Whether a track that crosses more than once should be decided per crossing from views near each crossing.

Whether a crossing the side review added from two track fragments (`source_ids`) should be read from those fragments' observations in the trace, which span more of the vehicle's passage than the support boxes at the line.

Whether the three-wheeler capture class should map to a study class of its own. Today it maps to none, so the bridge alone treats it as the review's `3W`, and the policy still reports such a track as `UNKNOWN` with the reason `unmapped_vehicle_type`.

Whether this result should reach Review Studio. Today it is a file beside the run.
