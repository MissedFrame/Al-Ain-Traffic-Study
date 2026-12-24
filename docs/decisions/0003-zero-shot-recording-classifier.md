# 0003: Offer a zero-shot recording classifier beside UVH-26

Status: accepted as an opt-in, 24 December 2026. It is off by default. The accuracy figures below are scored against a second labeller that is an AI and not the owner; they are provisional until the owner's label sheet is scored.

The figures under "Why" and "Trade-offs" are on tracks cut with the live-camera settings (YOLOv8n at 640 input), which is how the two benchmark clips were first built. A fully set-up Review Studio tracks an imported recording with YOLOv8m at 1280 input, and "Measured on recording tracks" gives the figures for that configuration.

## Decision

A recording can be sealed with a new classification policy, `siglip2_zero_shot`. For that policy the recording classifier does not run a second detector. It cuts up to five crops of each saved motor track from the retained video, scores every crop against text descriptions of the eleven capture classes with a frozen SigLIP 2 model, and decides the track from those scores. The result is published as `automatic-classification-v6.json`, with the capture class of every track beside its study class.

UVH-26 stays the default. Setting `ALAIN_RECORDING_CLASSIFIER=siglip2_zero_shot` before Review Studio starts seals newly imported recordings with the new policy. Recordings already sealed keep the policy they were sealed with.

The code is in `study_classification/zero_shot_policy.py` (which views, which class), `study_classification/zero_shot_scorer.py` (the model and its prompts) and `study_classification/recording_zero_shot.py` (the sealed recording run). The runtime is the one `scripts/setup-crop-classifiers.py` installs.

## Why

On the two benchmark clips the product's UVH-26 policy gets 75.7% and 47.9% of tracks right at light, medium and heavy. On the highway clip it finds 1 of 87 heavy vehicles, because UVH-26 labels tractor-trailers as light commercial vehicles and the product maps that label to medium. Better voting on the same detector reaches 83.1% and 69.7%, and the extra-large UVH-26 model 83.5% and 79.0%.

The code in this decision was run on the same two clips with its own view choice, the real model and its own decision rule: 575 of 605 tracks right (95.0%) on the city street and 236 of 238 (99.2%) on the highway. It needed no training data and no tuning for the second site.

It also answers in capture classes, which [decision 0001](0001-fine-grained-vehicle-capture-classes.md) needs before the ITC class lists can be reported, and UVH-26's label set cannot give.

## How a track is decided

A track is split into one part for every 200 ms of its life, five at most. In each part the best observation is kept: one clear of the picture edge first, then a larger one until its short side reaches 48 pixels, then the earlier one. Class never enters the choice. Each kept box is cropped with a 15% margin and letterboxed to the model's input.

The model scores a crop against each class independently, so the scores of one crop do not add up to one and a crop of road surface is weak for every class. Each view votes for its best class with that class's score. If the median of those best scores over the larger half of the crops, by pixel area, is below 0.02 the track shows no vehicle and stays `UNKNOWN` with the reason `typical_view_below_vehicle_floor`. Every view still votes, and the class with the highest total wins and maps to a study class through the `alain-lvmvhv-mc-v1-draft` scheme.

The stage-one label does not veto the answer. The UVH-26 policy rejects a motorcycle answer on a track stage one called a car, and the reverse. On the first benchmark clip most tracks stage one called a bus were cars, so its label is not reliable enough to overrule a classifier that is right 95% of the time.

## Measured on recording tracks

Both clips were rebuilt with the recording stage one (`--stage-one recording` in `scripts/benchmark-build-dataset.py`) and every track was labelled again by the AI second labeller. The tracks are fewer and longer: 469 on the street against 677, 335 on the highway against 315.

Run through this decision's own code on those tracks, the policy gets 418 of 441 right on the street (94.8%) and 284 of 296 on the highway (95.9%). The benchmark's replay of the UVH-26 policy gets 323 of 441 (73.2%) and 54 of 296 (18.2%): on the highway it leaves 131 of 179 light vehicles undecided and calls 50 of 102 heavy vehicles medium.

The longer tracks exposed a fault in the first version of the floor, which took the median over all five views. A recording track often starts far from the camera, where a real vehicle scores as low as road surface, and on the highway that version rejected 6 real vehicles. Taking the median over the larger half of the crops rejects 1, and 2 of the 3 highway tracks that show no vehicle. Replayed on the saved view scores of all four datasets, it rejects 1 real vehicle where the first version rejected 7, and 85 of 106 tracks that show no vehicle where the first version rejected 87. Five ways of choosing the views for the floor were compared on the same four datasets the figures are reported on.

On the street 6 of the 15 tracks that show no vehicle are rejected. They are a patch of kerb under trees that scores between 0.02 and 0.19, above the floor. Raising the floor to reject them rejects real vehicles on the highway, so it stays at 0.02.

## Trade-offs

Five views were chosen because scoring more did not help. On the stored benchmark scores, five evenly spread views per track gave 95.4% and 97.9%, and every stored view (22 per track on the street, 11 on the highway) gave 95.0% and 97.9%. Five views cost a fifth of the work: 145 seconds for the 306-second street clip on a GTX 1650 Ti, video decoding included. The number was read off the same two clips it is reported on.

The floor of 0.02 was set on the first clip and carried to the second without change. Taken over all five views, as first built, it rejected 31 of 32 tracks that show no vehicle on the first clip and 46 of 56 on the second, and one real car on the first.

A track the tracker moved from one vehicle to another gets one answer for both. This policy names whichever vehicle scored more, where a vote that needs agreement between views can abstain instead. The second labeller marked 40 of 677 tracks on the first clip and 21 of 315 on the second as showing two vehicles.

The policy classifies short tracks that the UVH-26 policy leaves undecided for lack of views. They were not in the benchmark, so their accuracy is unknown: 232 on the first clip and 178 on the second.

The receipt's policy block is rebuilt from the current prompt file and taxonomy when a receipt is read. Editing either makes older receipts unreadable as verified, the same way a change to the UVH-26 matching thresholds does. A prompt or mapping change that should keep old receipts needs a new policy ID.

The model needs Torch and Transformers, which the UVH-26 runtime does not hold, so the policy runs in its own environment. Review Studio does not start on Linux, so the path from an imported recording to a published receipt has not been run end to end. What was run: the unit tests on the sealed-recording fixture the UVH-26 tests use, the view choice, model and decision on real footage, and the model under the launcher's offline guard.

## Alternatives rejected

Replacing UVH-26 outright would change every new recording on evidence from two clips and one provisional answer key.

Fixing the two UVH-26 mapping faults (the unmapped `MUV` label and `LCV` always counting as medium) helps the default policy and is still worth doing, but better voting on UVH-26 topped out near 83% on the street clip.

A classifier trained on DINOv2 features scored 98.0% when trained and tested on the same clip, 93.7% on the highway when trained only on the street, and 79.3% the other way round. It needs more sites before it can be trusted on a new one.

Running the model through ONNX or OpenVINO would drop the Torch dependency and suit the CPU-only machines. It is the likely next step once the policy has proved itself, and was left out to keep this change to one runtime that already existed.

## Open questions

Whether a track the classifier calls not a vehicle should leave the counts, and where that is decided.

Whether the owner's labels confirm the second labeller's. The model and that labeller could share blind spots.

Whether the policy ID should change when the decision rule does. The floor now reads the larger half of the crops under the same ID, `zero_shot_track_v1`, because no receipt had been published with the first rule; the policy block gained `vehicle_floor_views`, so a receipt written with the first rule would no longer verify.

How the policy does on Gulf traffic, at dusk and at night, and on buses, minibuses and motorcycles, which the two clips barely contain.
