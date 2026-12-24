# 0002: Measure classifiers on fixed tracks with stored raw predictions

Status: accepted, 23 December 2026. No accuracy figure exists yet; the first label sheet is pending.

## Decision

Every change to vehicle classification is judged on a benchmark dataset before it reaches the product. A dataset is one fixed set of tracks cut from a video by the product's own stage one, one human label per track in capture classes, and one stored predictions file per classifier run. The tools live in `classifier_benchmark/`, the file formats in `classifier_benchmark/contract.py`, and the commands in [CLASSIFIER_BENCHMARK.md](../CLASSIFIER_BENCHMARK.md).

A predictions file stores what the model said for each view in the model's own labels, with every label score the model returned. Mapping those labels to capture classes and combining views into one answer per track both happen afterwards, in the scorer.

## Why

The product's own path from a recording to classified tracks runs through Review Studio, which does not start on Linux, and it reports only LV, MV, HV and MC. Waiting for that port would have delayed any measurement, and its output could not be scored against the eleven capture classes of [decision 0001](0001-fine-grained-vehicle-capture-classes.md).

Storing raw labels separates three questions that are otherwise tangled: whether the model sees the right thing, whether the class map reads its labels correctly, and whether the voting rule combines views well. A class map or a voting policy can be changed and rescored in seconds on a stored run. The first dataset showed why this matters: production leaves the label `MUV` unmapped and abstains on every track it dominates, which is a mapping fault and not a model fault.

Tracks come from the product's detector and tracker, so the benchmark measures the classifier on tracks of the kind the product hands it, including tracks that are not vehicles and vehicles split across several tracks.

Correction, 24 December 2026: the first datasets were built with the live-camera settings (YOLOv8n at 640 input, tracker profile `standard`). A fully set-up Review Studio tracks an imported recording with YOLOv8m at 1280 input and the tracker profile `confirmed-relative-center`. Figures from those datasets therefore describe the live configuration, and the recording configuration has not been measured yet.

## What it fixes in place

The unit is the track. A vehicle with ninety views counts once, and the cross-validation of a trained classifier never puts one track on both sides of a fold.

Labelling is blind. The page shows no model output, and tracks appear in an order fixed by a hash, so a sheet that stops partway is still a random sample.

The `production` policy replays the product's default recording policy step by step with the product's own functions, so the baseline is the product's first-pass behaviour and not an approximation written for the benchmark.

A human label whose reporting-scheme mapping is `null` is excluded at that scheme and counted against the open question that blocks it. A rate is never printed without its counts, and a class with fewer than ten tracks is reported as too few to judge.

## Trade-offs

The benchmark's `production` policy is the product's first pass only. The product re-scores up to three extra frames for undecided tracks, which needs inference on frames a stored run does not hold, so the baseline understates the product by that pass.

Views are stored 200 ms apart, the spacing production votes on. The product can fall back to a frame 100 ms later when a view goes unmatched and the benchmark cannot.

The benchmark imports private names from the product (`uvh26_shadow._decision`, `uvh26_detector._merge_query_detections`, `vision.live_uvh._Track`, `uvh26_matching._label_key`). Importing was preferred over copying thresholds that could drift; the cost is that a rename in the product breaks the benchmark at import.

One clip is one site, one camera angle and one recording. A result on it says which candidate is better on that view, not how accurate the product is in the field. The first clip is European urban traffic, used because no Gulf footage is available yet.

## Alternatives rejected

Porting Review Studio to Linux first would have measured the real product end to end, but it needs a native PostgreSQL cluster managed through Windows programs and would still have reported four classes.

Storing mapped classes instead of raw labels would have made the files smaller and the scorer simpler, and would have forced a model run for every mapping question.

Scoring per view would have given larger numbers of samples and misleading confidence, because views of one vehicle are not independent.

Pre-filling the labelling page with model answers would have made labelling faster and biased the labels toward the models being judged.

## Open questions

Whether the dataset step should store the product's recovery frames, so the baseline includes the recovery pass.

How to count a vehicle the tracker split into several tracks. Each fragment is labelled as the vehicle it shows, which is right for classification and overstates the count.
