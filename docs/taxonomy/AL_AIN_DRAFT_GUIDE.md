# Al Ain vehicle study taxonomy — draft guide

**Status: draft.** This guide transcribes the class examples on slide 7 of
`Traffic_data_collection_study_al_ain.pptx`; it is not a formally approved
classification standard. It supplies no numeric weight, axle, length, seating,
or other vehicle-size cutoffs. Do not invent such cutoffs. Label clear examples
using the slide's examples while keeping unresolved cases out of hard-class
labels. The taxonomy JSON is
[`config/taxonomies/alain-lvmvhv-mc-v1-draft.json`](../../config/taxonomies/alain-lvmvhv-mc-v1-draft.json).

No real reference photographs are included. Each class below has an empty
reference-image slot for a later example with recorded source permission. Do
not treat a presentation screenshot, web image, or model output as an approved
reference image or ground truth.

## Draft class guide

| Code | Slide 7 examples | Draft labeling direction | Reference image slot |
| --- | --- | --- | --- |
| LV | Passenger cars, sedans, SUVs, small pickups | Use for a clearly identifiable example from this set. | Pending a rights-cleared, owner-reviewed example. |
| MV | Vans, minibuses, small delivery vehicles | Use for a clearly identifiable example from this set. A small delivery vehicle remains MV where the visible body fits that description. | Pending a rights-cleared, owner-reviewed example. |
| HV | Trucks, trailers, tankers, large buses | Use for a clearly identifiable example from this set. The generic detector label `truck` alone does not establish HV. | Pending a rights-cleared, owner-reviewed example. |
| MC | Motorbikes, scooters | Use for a clearly visible motorbike or scooter. A generic `bicycle` prediction is not automatically converted to MC. | Pending a rights-cleared, owner-reviewed example. |

### Keep cases separate from guesses

- **Clearly visible class example:** record the supported study class and keep
  the generic observed label in its own field.
- **Small delivery truck with no clear body-type evidence:** set `study_class`
  to null, `human_label_status` to `unresolved`, and
  `ambiguity_reason` to `taxonomy_boundary`. Do not force MV or HV from the
  word “truck,” apparent pixel size, or detector class.
- **Bus with unclear size/type:** if the view does not distinguish a minibus
  from a large bus, retain null class with `unresolved` and
  `taxonomy_boundary`. The slide lists minibuses under MV and large buses under
  HV but gives no dividing threshold.
- **Scooter predicted as bicycle:** preserve `observed_label=bicycle`; do not
  automatically map it to MC. If a human can clearly identify a scooter,
  annotate the human study class as MC and record `generic_label_mismatch`. If
  not, leave the class null and unresolved.
- **Person or an actual bicycle:** keep its generic label, set study class to
  null, and mark `human_label_status=not_applicable`. These are outside the four
  vehicle study totals.
- **Poor view:** use null class and `unresolved` with a reason such as
  `insufficient_visual_evidence`, `occlusion`, `truncation`, or `blur`; do not
  confuse a poor view with an unknown vehicle type.

The codes `LV`, `MV`, `HV`, and `MC` describe the study categories. Generic
detection labels (`person`, `bicycle`, `car`, `motorcycle`, `bus`, `truck`) are
preserved independently; there is no automatic generic-to-study mapping.

### Passage counting note

For pilot bookkeeping only, one tractor with its attached trailer is treated
as one vehicle passage. This is a working interpretation for the draft workflow,
not a formal rule stated by the presentation. Detached trailers and unusual
combinations remain unresolved until the study owner clarifies how they should
be counted. This convention does not set an LV/MV/HV threshold.

## Human annotation fields

Use the same fields in CVAT exports, adjudication records, and dataset sidecars:

| Field | Contract |
| --- | --- |
| `taxonomy_version` | `alain-lvmvhv-mc-v1-draft`; a changed definition requires a new version. |
| `observed_label` | Preserve the generic label independently of the study class. |
| `study_class` | `LV`, `MV`, `HV`, `MC`, or null. Null for non-applicable, unresolved, or unadjudicated examples. |
| `human_label_status` | `draft`, `annotated`, `reviewed`, `adjudicated`, `unresolved`, or `not_applicable`. This is human workflow state, not model output state. |
| `ambiguity_reason` | Null or one of the reasons listed in the taxonomy JSON. Keep the reason distinct from the label status. |
| `visual_subtype` | Optional visible descriptor such as sedan, SUV, small pickup, van, minibus, delivery vehicle, truck, trailer, tanker, bus, motorbike, or scooter; do not treat it as an extra study category. |

Do not train hard four-class targets from null classes or records with status
`draft`, `unresolved`, or `not_applicable`. Keep these records available for
coverage and review analysis. Model assessment status is a separate runtime
contract and is not defined by this human-label guide.

## Unresolved taxonomy decisions

Keep an open decision log for at least:

1. How the study distinguishes a small delivery truck from a heavy truck when
   the visible body type is not decisive.
2. How it distinguishes a minibus from a large bus where seating/body evidence
   is unclear.
3. How to classify unusual pickup, trailer, and vehicle combinations beyond
   the slide examples.
4. Whether the passage-counting convention for attached tractor-trailers is
   acceptable for the study output.

Clear examples from any listed class can be labeled while these items remain
open. Update the decision log and create a new taxonomy version when an owner
decision changes a class rule; do not rewrite labels silently.
