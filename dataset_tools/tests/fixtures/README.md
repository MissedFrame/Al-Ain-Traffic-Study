# CVAT export fixture

`cvat_2_82_project.xml` originates from a real, local CVAT Community 2.82.0
project export of a generated one-second, 10 FPS red-rectangle video. The source
export SHA-256 was
`50a25fb3877c4ce1ececaa369195020415007e34391bcdfba7b8e092429191bf`.

Project/task names, owners, assignees, timestamps, tracker URLs, and segment
URLs were removed. Track geometry, frame numbers, interpolation flags,
project/task/track relationships, label definitions, and eight annotation
attributes retain the native export structure. No video is included here.

The `reviewed` LV attributes were inserted by a synthetic API smoke test for
serialization coverage. They are fabricated test values, not human review,
vehicle ground truth, source permission, or training data. Tests pair the XML
with clearly marked synthetic P1 records only.
