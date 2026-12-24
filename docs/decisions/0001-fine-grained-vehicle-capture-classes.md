# 0001: Capture fine-grained vehicle classes and map them to each reporting scheme

Status: accepted, 23 December 2026. The client class lists it targets are unverified.

## Decision

Vehicles are labelled and classified with eleven capture classes, and every client report is derived from them through a published mapping. The four classes LV, MV, HV and MC stop being the only thing the pipeline records and become one of several reporting schemes.

The capture classes are motorcycle, car, pickup, van, minibus, bus, two-axle rigid truck, rigid truck with three or more axles, rigid truck with axle count not visible, articulated truck, and other. They are defined in [`config/taxonomies/vehicle-capture-classes-v1-draft.json`](../../config/taxonomies/vehicle-capture-classes-v1-draft.json), which also carries three mappings: the seven classes and the six default groups attributed to the Integrated Transport Centre, and the existing four-class grouping. `dataset_tools/capture_classes.py` loads the file and rejects any mapping that omits a capture class, targets a code outside its scheme, or leaves a class unmapped without naming the open question that blocks it.

A capture class maps to `null` wherever the client definition is unknown. Nothing downstream may fill that gap with a guess.

## Why

The survey scope requires vehicle classification that follows ITC guidelines. The 2024 Abu Dhabi Transport Impact Studies Guidelines (ADG 39/2024) appear to define two lists: six default groups (motorcycles, passenger cars, buses, heavy goods vehicles, light goods vehicles, other) and seven classes for automatic counts (motorcycles, cars and taxis, vans, buses, two-axle rigid, three-axle rigid, articulated). Both keep buses separate. The four-class grouping places minibuses in MV and large buses in HV, so no arrangement of LV, MV, HV and MC can produce either list. [HSR_SURVEY.md](../HSR_SURVEY.md#tube-counts-and-class-mapping) already states the constraint: a four-class detector cannot recover the distinctions of additional authority categories.

A class decision is cheap to coarsen and impossible to refine after the fact. Recording the finer class once lets the same reviewed labels produce any of the three schemes, and a fourth if the client specifies one, without re-running video or relabelling.

The classes that carry open client definitions are kept apart for the same reason. A pickup may be a car or a light goods vehicle depending on the authority, so it has its own class and its mapping is decided in one place when the answer arrives.

Pneumatic tube counters classify by axle count and spacing. Splitting rigid trucks by axle count on the video side gives the turning counts and the tube counts a level at which they can be compared.

## Trade-offs

Eleven classes cost more to label than four and several are rare, so the training set needs deliberate sampling of buses, rigid trucks and motorcycles. Per-class accuracy figures for rare classes will carry wide confidence intervals until enough examples exist.

Axle count is often unreadable from an elevated or head-on view. `RIGID_TRUCK_AXLES_NOT_VISIBLE` records that honestly, at the price of a class that cannot be placed in the seven-class list without human review of another view.

Rigid trucks with three axles and with four or more share one capture class. If the client assigns four-axle rigid trucks elsewhere, that class must be split and its examples relabelled. The question is listed in the taxonomy so the risk is visible.

The client lists come from search excerpts of unofficial copies of ADG 39/2024; the official text was not retrievable. Both schemes are marked `unverified`, and six of their mappings are `null`. A submission in those schemes stays blocked until the definitions are confirmed, which is the intended behaviour. Record 0004 later allowed the recording report to show both lists as draft model estimates, with every undefined class in a row of its own.

The existing code still assumes four classes: `training_tools.CLASS_ORDER`, the UVH-26 class map in `study_classification/uvh26_matching.py`, the classification bundle check in `study_classification/bundle.py`, the CVAT label template in `dataset_tools/annotation.py`, and `mapping.video_classes` in the survey plan. This record changes none of them. Each is migrated when the step that needs it is built, with the four-class scheme kept as a supported output throughout.

## Alternatives rejected

Keeping LV, MV, HV and MC as the capture classes was rejected because it cannot report buses separately and would force relabelling as soon as the client list is confirmed.

Adopting the seven client classes directly as capture classes was rejected because the list is unverified, has no place for pickups or for vehicles whose axles are not visible, and would bake one authority's scheme into the labels.

A free-text subtype beside the four-class label, as the `visual_subtype` attribute in the CVAT template allows today, was rejected because unconstrained text cannot be validated, mapped or scored.

Waiting for the client definitions before choosing any scheme was rejected because baseline measurement and labelling tooling do not depend on the answers, and the capture classes were chosen so that each plausible answer changes a mapping, not a label.

## Open questions for the client

The taxonomy file lists them under `open_questions`: which list applies to turning movement counts, how pickups are reported, the minibus threshold, the group of a two-axle rigid truck in the six-group list, the class of rigid trucks with four or more axles, the fallback when axles are not visible, and how other vehicles are reported.
