# 0003: Offer a zero-shot recording classifier beside UVH-26

Status: accepted as an opt-in, 24 December 2026. It is off by default. The accuracy figures below are scored against a second labeller that is an AI and not the owner; they are provisional until the owner's label sheet is scored.

The figures under "Why" and "Trade-offs" are on tracks cut with the live-camera settings (YOLOv8n at 640 input), which is how the two benchmark clips were first built. A fully set-up Review Studio tracks an imported recording with YOLOv8m at 1280 input, and "Measured on recording tracks" gives the figures for that configuration. "Second version of the rule" describes the rule as it now stands, policy `zero_shot_track_v2`, and its figures in capture classes and in the client's lists on three clips.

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

The model scores a crop against each class independently, so the scores of one crop do not add up to one and a crop of road surface is weak for every class. Each view votes for its best class with that class's score, and the class with the highest total wins and maps to a study class through the `alain-lvmvhv-mc-v1-draft` scheme. A pickup or a van that wins must also lead the car description: averaged over the track's views its score has to be at least 0.03 above the car score, otherwise the track is a car with the reason `near_tie_with_car`.

Before the vote the track must show a vehicle. Each crop is also scored against eighteen descriptions of things that are not vehicles (road surface, kerb, foliage, buildings, signs, barriers), listed in `config/classification/zero-shot-contests-v1-draft.json`. In at least one crop the best class must match at least as well as the best of those descriptions; a track where background wins every crop stays `UNKNOWN` with the reason `background_beats_vehicle`. Both sides are logits of the same crop, so no threshold is set.

A track the vote places in any truck class has its type settled by a second question, because the class descriptions of rigid and articulated trucks both fit an articulated truck. The views whose tracked box is at least 48 pixels on its short side, or all views when none is, are asked which fits better: descriptions of tractor and trailer combinations, of rigid truck bodies, of vans or of buses. The answer is the mean over the larger half of those views. Articulated gives `ARTICULATED_TRUCK`; rigid gives `RIGID_TRUCK_AXLES_NOT_VISIBLE`, because nothing here counts axles; van or bus takes the vehicle back out of the trucks. When no view is readable the track gets `RIGID_TRUCK_AXLES_NOT_VISIBLE` with the reason `no_readable_truck_view` unless the answer was van or bus. The two axle-count classes are never published.

The stage-one label does not veto the answer. The UVH-26 policy rejects a motorcycle answer on a track stage one called a car, and the reverse. On the first benchmark clip most tracks stage one called a bus were cars, so its label is not reliable enough to overrule a classifier that is right 95% of the time.

## Measured on recording tracks

Both clips were rebuilt with the recording stage one (`--stage-one recording` in `scripts/benchmark-build-dataset.py`) and every track was labelled again by the AI second labeller. The tracks are fewer and longer: 469 on the street against 677, 335 on the highway against 315.

Run through this decision's own code on those tracks, the policy gets 418 of 441 right on the street (94.8%) and 284 of 296 on the highway (95.9%). The benchmark's replay of the UVH-26 policy gets 323 of 441 (73.2%) and 54 of 296 (18.2%): on the highway it leaves 131 of 179 light vehicles undecided and calls 50 of 102 heavy vehicles medium.

The longer tracks exposed a fault in the first version of the floor, which took the median over all five views. A recording track often starts far from the camera, where a real vehicle scores as low as road surface, and on the highway that version rejected 6 real vehicles. Taking the median over the larger half of the crops rejects 1, and 2 of the 3 highway tracks that show no vehicle. Replayed on the saved view scores of all four datasets, it rejects 1 real vehicle where the first version rejected 7, and 85 of 106 tracks that show no vehicle where the first version rejected 87. Five ways of choosing the views for the floor were compared on the same four datasets the figures are reported on.

On the street 6 of the 15 tracks that show no vehicle are rejected. They are a patch of kerb under trees that scores between 0.02 and 0.19, above the floor. Raising the floor to reject them rejects real vehicles on the highway, so it stays at 0.02.

## Second version of the rule

The owner decided that the client's class lists are the target, so the rule is now judged on the capture class and on both lists. A third clip was added: a Bangkok road in daylight filmed from kerb height, with 557 labelled vehicles of which 160 are motorcycles and 73 pickups, labelled like the others by the AI second labeller.

The first version, measured that way through this decision's own code, got the capture class right for 406 of 443 tracks on the street (91.6%), 214 of 296 on the highway (72.3%) and 389 of 557 in Bangkok (69.8%). Two faults account for most of it. Articulated trucks were named 0 of 8 times on the street and 27 of 87 on the highway, because an articulated truck scores about as high on the rigid descriptions as on its own. And in Bangkok the floor of 0.02 rejected 73 real vehicles, 62 of them cars in large, sharp views: seen from kerb height the right class still ranks first, but its score is 0.002 to 0.05 where the same class scores 0.6 to 0.9 from above. An absolute score does not carry across camera heights.

The second version, described under "How a track is decided", gets 418 of 443 (94.4%), 264 of 296 (89.2%) and 436 of 557 (78.3%). In the client's seven-class list that is 416 of 427 (97.4%), 202 of 230 (87.8%) and 384 of 475 (80.8%), against 94.4%, 67.8% and 71.4% before; at light, medium and heavy it is 421 of 441, 283 of 296 and 474 of 549. Articulated trucks are named 8 of 8 and 77 of 87 times, and of the 24 rigid trucks on the first two clips one is called articulated. Real vehicles left without a class are 2, 3 and 8, and tracks that show no vehicle and still get a class are 0 of 15, 0 of 3 and 2 of 11. The product code reproduced the research decisions track for track on all three clips.

What was fitted where: the background descriptions and the choice between 72 ways of reading them were made on the first two videos, and Bangkok was scored afterwards without change. The truck-type descriptions were fixed before measuring, and the way of reading them was checked across the first two clips in both directions; no reading was worse than the first version on either clip. Neither step has a tuned number. A threshold tuned on one clip sat 0.5 to 1.5 logits from the other clip's best value, which is why none is used.

Rigid trucks are too few to judge the truck question finely: 24 on the first two clips. Calling every truck articulated would score within a few tracks of any of these routes, so what the truck question is worth is that it does so without calling rigid trucks articulated.

On a fourth clip, a junction in the United States filmed from the ground at night with 240 labelled vehicles, the second version gets 190 right at light, medium and heavy (79.2%) and 160 in capture classes; the first version's rule replayed on stored scores gets 175. Forty real vehicles are left without a class, typically blurred rears 30 pixels high, and the tracks that show no vehicle score no lower than they do, so no threshold would recover them.

What stays wrong: in Bangkok 27 cars, 10 vans and 6 pickups are called motorcycles because a motorcycle rides inside the same box, 11 of 32 passenger vans are called minibuses, and 6 of 8 three-wheeled taxis are called motorcycles. Rigid trucks the vote calls a van or a pickup, 9 on the first two clips, never reach the truck question. The margin between vehicle and background is thinner at kerb height (scenery sits 0.95 logits below zero in Bangkok against 4.6 and 4.9 on the first two clips), so the rule needs more ground-level footage before it is trusted there.

Four other routes were measured on the same crops with the same scorer and not taken. Larger SigLIP 2 models with the first version's prompts and rule: the best, so400m at 256 pixels, got 406, 244 and 341 capture classes right, 991 of 1,296 against the base model's 1,009, at a fifth to a tenth of the speed; a larger model reads the overlapping truck descriptions more literally. A logistic head on the image embeddings, trained on public truck pictures only and used only for the truck type: 412 and 264 on the first two clips, close to the truck question above, but where it draws the line moves with the training data and it needs attribution for that data. A small generative vision-language model run locally as a second step (Qwen3-VL-2B with 4-bit weights, asked closed questions about tracks the first version called a van, pickup, bus or truck): 418 and 272 capture classes right on the first two clips, level with the truck question on the street and 8 tracks ahead on the highway, but it finds only 4 of 8 street articulated trucks, needs a second runtime and a 4.3 GB download, takes 4 seconds per truck on this card, and answers "cannot tell" by the position of the option and not by the picture. No model counted axles: each gave the same count for every truck. Naming two or three-plus axles from the body type, and a separate pickup-or-van question, were measured and left out: the first guesses a count the model cannot see, and the second made 95 of 144 alternative readings worse on the highway.

## Trade-offs

Five views were chosen because scoring more did not help. On the stored benchmark scores, five evenly spread views per track gave 95.4% and 97.9%, and every stored view (22 per track on the street, 11 on the highway) gave 95.0% and 97.9%. Five views cost a fifth of the work: 145 seconds for the 306-second street clip on a GTX 1650 Ti, video decoding included. The number was read off the same two clips it is reported on.

The first version had a floor of 0.02, since replaced by the comparison with background descriptions. It was set on the first clip and carried to the second without change. Taken over all five views, as first built, it rejected 31 of 32 tracks that show no vehicle on the first clip and 46 of 56 on the second, and one real car on the first.

A track the tracker moved from one vehicle to another gets one answer for both. This policy names whichever vehicle scored more, where a vote that needs agreement between views can abstain instead. The second labeller marked 40 of 677 tracks on the first clip and 21 of 315 on the second as showing two vehicles.

The policy classifies short tracks that the UVH-26 policy leaves undecided for lack of views. They were not in the benchmark, so their accuracy is unknown: 232 on the first clip and 178 on the second.

The receipt's policy block is rebuilt from the current prompt file and taxonomy when a receipt is read. Editing either makes older receipts unreadable as verified, the same way a change to the UVH-26 matching thresholds does. A prompt or mapping change that should keep old receipts needs a new policy ID.

The model needs Torch and Transformers, which the UVH-26 runtime does not hold, so the policy runs in its own environment. Review Studio does not start on Linux, so the path from an imported recording to a published receipt has not been run end to end. What was run: the unit tests on the sealed-recording fixture the UVH-26 tests use, the view choice, model and decision on real footage, and the model under the launcher's offline guard.

## Alternatives rejected

Replacing UVH-26 outright would change every new recording on evidence from two clips and one provisional answer key.

Fixing the two UVH-26 mapping faults (the unmapped `MUV` label and `LCV` always counting as medium) helps the default policy and is still worth doing, but better voting on UVH-26 topped out near 83% on the street clip.

A classifier trained on DINOv2 features scored 98.0% when trained and tested on the same clip, 93.7% on the highway when trained only on the street, and 79.3% the other way round. It needs more sites before it can be trusted on a new one.

Running the model through ONNX or OpenVINO would drop the Torch dependency and suit the CPU-only machines. It is the likely next step once the policy has proved itself, and was left out to keep this change to one runtime that already existed.

## Third version of the rule

Eight further clips were run on 26 and 27 December 2026: two Indian junctions, a New York avenue, a Melbourne roundabout, a British motorway queue at dusk, a highway seen from a bridge and two roads seen from above. Nobody has labelled them. Claude read up to 60 randomly drawn pictured tracks per clip, 407 in all after leaving out 7 that show three parked vehicles at once, and wrote down for each the classes that count as right. That reading is weaker evidence than the labelled clips and is used here as a second opinion, not as the measure.

The second version got the vehicle type right on 293 of the 407 (72.0%). Two faults stood out. Real vehicles were left without a class: 37 of the 114 misses, among them cars lost in headlight glare, motorcycles seen from above and a police car with its lights on. And cars were called pickups or vans: of the 36 pickup answers in the sample 9 were right.

The background question now needs every crop to look like background. On the four labelled clips no scenery track on the street or the highway has a single crop a class describes better than background, while most rejected vehicles have one. Real vehicles left without a class fall from 2, 3, 8 and 40 to 0, 2, 1 and 10; tracks that show no vehicle and still get a class rise from 0 of 15, 0 of 3, 2 of 11 and 0 of 3 to 0, 0, 4 and 2. The rule has no number to tune. Asking for two such crops, or for one among the larger half, recovered fewer vehicles (44 and 24 still lost against 13) for one to three fewer scenery tracks.

A pickup or a van that wins the vote must lead the car description by 0.03 on average over the track's views. The scores are independent per class, and a car scores almost as high on the pickup and van descriptions as on its own, so a narrow win is not evidence. Among tracks called a pickup, the lead tells the real ones from cars with an area under the curve of 0.96 on the highway, 0.93 in Bangkok and 0.87 at night, and for vans 0.95 or more on every clip. The lead was chosen on the four labelled clips only, where 0.02 and 0.03 score within one track of each other and 0.05 loses eight; the eight new clips were scored afterwards without change.

Through the product code the third version gets the capture class right for 420 of 443 on the street (94.8%), 265 of 296 on the highway (89.5%), 455 of 557 in Bangkok (81.7%) and 196 of 240 at night (81.7%), against 418, 264, 436 and 160. In the client's seven-class list that is 419 of 427, 206 of 230, 406 of 475 and 150 of 183; at light, medium and heavy it is 424 of 441, 285 of 296, 485 of 549 and 218 of 240. On the eight new clips the type is right on 321 of 407 (78.9%) and light, medium or heavy on 345 (84.8%), against 293 and 322.

Four other changes were measured the same way and left out. Choosing views that no other box overlaps gained 12 tracks on the labelled clips and lost 6 on the new ones. Choosing the largest view of each part gained 14 at night and in Bangkok, lost 2 on the first two clips and left 6 more Bangkok vehicles without a class. Using the stage-one label when no view is readable gained 26 on the new clips and lost 36 on the street and the highway, where small pickups and vans are named correctly. Holding motorcycles to a lead over cars gained 19 on the labelled clips, 18 of them in Bangkok, and lost 9 on the new ones.

What stays wrong on the new clips: three-wheeled taxis have no class of their own and account for 20 of the 86 remaining misses; city buses are called minibuses and box trucks vans in New York; distant cars are still called pickups when the pickup description leads clearly, 8 times on the highway seen from a bridge; and the tracker splits vehicles in crowded scenes, so track counts there are well above vehicle counts.

## Open questions

Whether a track the classifier calls not a vehicle should leave the counts, and where that is decided.

Whether the owner's labels confirm the second labeller's. The model and that labeller could share blind spots.

Whether a rigid truck should be given a two-axle or three-plus-axle class inferred from its body type. Today every rigid truck is published as axles not visible, which the client's seven-class list has no code for, so those trucks appear as awaiting a definition. The inference agreed with the counted axles on 17 trucks; it is the owner's decision.

The policy ID changed to `zero_shot_track_v2` with the second version of the rule and to `zero_shot_track_v3` with the third. The receipt stays version 6 with the same row fields, because no receipt had been published; one written under an earlier ID would no longer verify. `near_tie_with_car` is a new reason for light vehicles.

How the policy does on Gulf traffic, at dusk and at night, and on buses and minibuses, which the three clips barely contain. Motorcycles are now covered by the Bangkok clip, where 159 of 160 are right.
