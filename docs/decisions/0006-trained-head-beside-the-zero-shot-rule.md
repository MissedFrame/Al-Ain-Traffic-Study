# 0006: Let a trained head name the class of the vehicles the zero-shot rule accepts

Status: accepted as an opt-in, 29 December 2026. It is off by default and the zero-shot rule of [record 0003](0003-zero-shot-recording-classifier.md) is unchanged. Every accuracy figure below is scored against labels and a spot check made by an AI and not by the owner; they are provisional until a person's labels are scored.

## Decision

A recording can be sealed with a third classification policy, `siglip2_trained_head`. It runs the zero-shot classifier of record 0003 with one addition: a small trained head reads the same picture embedding the text descriptions are scored against, and for every vehicle the zero-shot rule accepts, the head and the description scores together name the capture class. The decision rule is `zero_shot_head_track_v5`. The result is published as `automatic-classification-v6.json`, the receipt the zero-shot policy writes, with the rule's ID and the digests of the head in its policy block.

UVH-26 stays the default and `siglip2_zero_shot` keeps rule `zero_shot_track_v4`. Setting `ALAIN_RECORDING_CLASSIFIER=siglip2_trained_head` before Review Studio starts seals newly imported recordings with the new policy. A recording keeps the policy it was sealed with, and a receipt is accepted only when its rule is the one its recording was sealed for.

The head is two files in `config/classification`: `zero-shot-head-v1-draft.json` describes it and `zero-shot-head-v1-draft.safetensors` holds 12 rows of 768 weights and 12 biases, 37 KB. The code is in `study_classification/zero_shot_head.py` (reading and checking the head), `study_classification/zero_shot_scorer.py` (applying it), `study_classification/zero_shot_policy.py` (`decide_with_head`, `head_policy`, `RULES`) and `study_classification/recording_zero_shot.py` (which rule a sealed policy name means). `scripts/field-zero-shot.py --trained-head` applies the same rule to the crossings of a field run ([record 0005](0005-zero-shot-class-for-field-crossings.md)).

## How a track is decided

The fourth rule decides the track first, unchanged. When it gives no capture class (no views, background beats every class in every view, or a tie) or names a three-wheeler, that answer stands. The head has almost nothing to learn those two decisions from: 32 scenery tracks and 8 three-wheelers in all the labelled footage.

For every other track the class is chosen again from two scores per class, each averaged over the track's views. The first is the head's log probability of the class. The second is the class's log share of the description scores: a softmax over the twelve class logits of the view. The class with the highest sum of the first and `zero_shot_weight` times the second wins; the weight is 1.0 and is stored in the head file. The head may answer with any class it was fitted on except the three-wheeler and the no-vehicle class. The reason published is `trained_head_with_zero_shot_scores`. The pickup-or-van guard and the truck-type question of the fourth rule are not asked again, since the head was fitted on those distinctions directly.

The head is a multinomial logistic regression on the L2-normalised attention-pooled image embedding of SigLIP 2, the vector the scorer already computes. The scorer appends the head's log probabilities to the row of prompt logits it returns for a crop, so a track costs one matrix product more and no second model.

## What the head was fitted on

Four clips from YouTube, each published under a Creative Commons Attribution licence, built into benchmark datasets with the recording stage one and labelled track by track by the AI second labeller of record 0003:

| Dataset | Credit | Labelled tracks | Views |
| --- | --- | --- | --- |
| `youtube-MNn9qKG2UFI-recording`, city street from above | Karol Majek | 458 | 2,216 |
| `youtube-TW3EH4cnFZo-recording`, highway from above | Tuma Time | 299 | 1,456 |
| `youtube-zUzUj4W9DOA-recording`, Bangkok road at kerb height | 高橋秀夫 | 568 | 2,668 |
| `youtube-amPWAAN6flM-recording`, junction at night | Mood Transition | 243 | 1,154 |

A track gives its label to the views the recording classifier itself would choose and crop, at most five, so the head is fitted on the pictures it later reads. A track the labeller marked as showing no vehicle is fitted as a class of its own, `NOT_A_VEHICLE`, so that the head does not have to explain scenery with a vehicle class; it never answers with it. Unresolved tracks are left out. The regression uses C = 10 and no class weighting. The head file records the digest of every label sheet and of every source video, the licence and the credit.

The classes are far from balanced: 853 cars, 199 pickups, 169 vans, 167 motorcycles, 99 articulated trucks, 30 rigid trucks across three classes, 9 buses, 8 three-wheelers, 2 others and no minibus. The head cannot name a minibus at all.

`scripts/train-zero-shot-head.py` fits a head from any set of labelled benchmark datasets and writes it under a new name; it refuses to write over an existing head. The shipped head is what that script wrote from the four datasets above.

## Why

The fourth rule confuses classes whose descriptions fit the same picture. In Bangkok 27 cars, 10 vans and 6 pickups are called motorcycles because a rider shares the crop, and on the spot check a car is often called a pickup. No rewording of the descriptions fixed these without breaking another clip, which is how the fourth rule came to carry two guards and a second question.

A head fitted on labelled pictures learns exactly those distinctions, but alone it follows the cameras it was fitted on. On the spot check it was better than the fourth rule at vehicle type and worse at light, medium and heavy, and it gives almost every scenery track a class. The description scores carry over to a new camera because they were never fitted to any. Added together, the two were right more often than either alone on footage neither had seen.

## Measured

The protocol keeps fitting and scoring apart. For each of the four labelled clips a head was fitted on the other three, with its settings chosen on those three by leaving each out in turn, and scored on the fourth. For the eight unlabelled clips of the spot check (407 randomly drawn tracks, up to 60 per clip) the settings were chosen by leaving one labelled clip out at a time and the head was fitted on all four. No variant was fitted or tuned on the spot-check clips. The fourth rule's margins were tuned on the four labelled clips, so its figures there flatter it.

| | Four labelled clips, type | Light, medium, heavy | Spot check, type | Light, medium, heavy |
| --- | --- | --- | --- | --- |
| Fourth rule | 1,343 of 1,536 (87.4%) | 1,412 of 1,526 (92.5%) | 330 of 407 (81.1%) | 354 of 407 (87.0%) |
| Head alone | 1,381 (89.9%) | 1,453 (95.2%) | 335 (82.3%) | 349 (85.7%) |
| Head, fourth rule keeps no-class and three-wheelers | 1,344 (87.5%) | 1,438 (94.2%) | 335 (82.3%) | 349 (85.7%) |
| Head on the description scores instead of the embedding | 1,357 (88.3%) | 1,434 (94.0%) | 344 (84.5%) | 354 (87.0%) |
| Head with the description scores (this decision) | 1,371 (89.3%) | 1,455 (95.3%) | 348 (85.5%) | 365 (89.7%) |

On the spot check this decision gets 26 tracks right that the fourth rule gets wrong and 8 wrong that it gets right at vehicle type, and 17 against 6 at light, medium and heavy. With every combination of C (1, 10, 100, 1000) and weight (0.5, 1, 2) and no class weighting, the spot check gave 338 to 348 tracks right at type and 353 to 366 at light, medium and heavy, so the gain at type does not hang on the settings and the gain at light, medium and heavy is smaller and less certain.

Held out, the head alone gives a class to 27 of the 32 scenery tracks, which is why the fourth rule keeps that decision. Per clip, held out, this decision against the fourth rule at type: street 413 against 420 of 443, highway 265 against 265 of 296, night 180 against 196 of 240, Bangkok 513 against 462 of 557. In Bangkok 2 vehicles are called motorcycles in error where the fourth rule has 43. On the night clip it calls 44 cars pickups where the fourth rule calls 14; both are light vehicles, so light, medium and heavy still rises there from 218 to 226 of 240. Buses fall from 7 to 3 of 9.

The shipped head and this decision's own code (view choice, scorer with the head, `decide_with_head`) were then run on all twelve clips on a GTX 1650 Ti. On the spot check they get 348 and 365 of 407, the experiment's figures; of the 3,234 benchmark tracks of the eight clips, 6 get another class than in the experiment, whose head was fitted from the same pictures in another order, and none of the 6 changes a spot-check result. From the same scored views the fourth rule's decisions are identical to its saved ones on every track of all twelve clips, so the scorer change left it untouched. Over all 5,270 motor tracks of the eight clips the new rule gives 621 another capture class than the fourth: light vehicles rise from 1,757 to 2,045, medium fall from 462 to 308, heavy from 261 to 201 and motorcycles from 1,402 to 1,334; tracks with a class are 84.5% against 84.4%. Scoring took 38 to 70 ms per view with video decoding, as before, and peak GPU memory was 546 MB. On the four labelled clips the shipped head gets 1,462 of 1,536 at type and 1,486 of 1,526 at light, medium and heavy, but it was fitted on those tracks, so that is not a measurement.

## Trade-offs

The shipped head has seen all four labelled clips, so there is no labelled footage left to score it on. Its only untouched measurement is the spot check, which is 407 tracks judged by an AI from contact sheets. The next labelled clip should be scored before it is added to the fitting.

The head moves the answer towards what the labelled footage holds. Nine buses, thirty rigid trucks and no minibus are too few; a recording with many of those is where this rule is most likely to be worse than the fourth, and the night clip shows it can trade one light class for another under poor light. More labelled footage is the remedy, not a change to the rule.

The receipt's policy block is rebuilt from the head file when a receipt is read, as it is from the prompt file. Replacing the head file makes older receipts of this policy unreadable as verified. A refitted head that should keep old receipts needs a new policy ID.

The head is fitted on labels an AI wrote. Wrong labels are fitted too, and the same labeller's habits are in the spot check that scores it.

Review Studio does not start on Linux, so the path from an imported recording to a published receipt has not been run end to end for this policy either. What was run: the unit tests on the sealed-recording fixture, the fitting, and the view choice, model, head and decision on real footage.

## Alternatives rejected

Changing how the views of a track vote, with the fourth rule otherwise unchanged, was measured on the same footage. Leaving out views under 64 pixels when a larger one exists lost 4 spot-check tracks at type. Weighting each view by its lead over the second class gained 4 without the size floor and 1 with it, and averaging the class logits over the views gained 2 while gaining 32 on the labelled clips the rule was tuned on. None of these is beyond what 407 tracks can tell apart, so the vote stays as it is.

Fitting the head only on classes that have a study class, without scenery, three-wheelers or others, is simpler and scored 346 and 360 on the spot check and 1,374 and 1,452 held out on the labelled clips. It is within a few tracks of this decision either way; the fitted form was kept because it is the one whose figures were reported first.

Weighting classes equally when fitting made every spot-check figure at type worse (327 to 339), because it trades cars, the commonest class by far, for the rare ones.
