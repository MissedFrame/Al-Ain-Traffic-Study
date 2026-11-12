# Classification contract v1

The two JSON Schemas describe the phase-4 wire and composite-bundle shapes.
Python validators additionally enforce timestamps, score normalization, derived
classes, hashes, safe files, readiness and cross-asset approval bindings.
Schema validation alone cannot approve a model or prove independent review.

`assessment.example.json` is fabricated metadata for contract development.
Its hashes, identities and scores are illustrative; it is not model evidence,
training data, a real assessment or an approval record.

No active bundle pointer or approved classifier is supplied. The feature flag
defaults to false, and the application also requires phase-5 durable handoff
and registry camera integration before it can launch classification. Offline
shadow inspection is read-only and does not authorize production classes.

Each asset path is relative to its bundle directory. Tracker JSON uses the
canonical sorted compact representation plus a trailing newline matching
`study_classification.pipeline.TRACKER_CONFIG`. A pointer switches only one
verified composite selection; it cannot silently rewrite detector/tracker
configuration. Bundle mismatch fails closed for classification.
