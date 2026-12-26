# Review a local vehicle count

Use this Windows source-checkout tool to test a single, uninterrupted MP4 up to **180 seconds**. It uses the field tracker and additional image models to suggest vehicle types. It runs locally and leaves the original video and field review ledger unchanged. Keep the output folder private because it contains vehicle images.

## Prepare the workstation

1. Follow [Source checkout](SOURCE_CHECKOUT.md) to prepare the project Python, backend environment, OpenVINO detector and local Studio UVH-26 GPU environment. Reserve the NVIDIA GPU for this run.
2. From the checkout root in PowerShell, run the model setup once. It needs access to the model sources.

```powershell
$python = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
& $python -B -I -S scripts/setup-itc-vision.py
```

Recognition expects the local SigLIP2, axle detector and Qwen assets in `.toolchain/itc-vision`. Append `--verify` to the setup command to check the installed files offline. The launcher checks the prerequisites and stops if any are missing. It does not install software or download weights.

The models use [Google SigLIP 2](https://huggingface.co/google/siglip2-base-patch16-224), [the axle detector](https://huggingface.co/oipi/axle-detection-and-counting), and [Qwen3-VL 2B](https://huggingface.co/Qwen/Qwen3-VL-2B-Instruct). The setup verifies exact checkpoint hashes. These pretrained models add offline inference without training on the evaluation footage. The images stay on the local computer. The models require roughly 6 GB of disk space plus their software environments. Inspect the relevant checkpoint and software licenses before distribution.

## Run a clip

In VS Code use **Tasks → Run Task → Review seven ITC vehicle classes in a local video**. That task uses the default horizontal test line. The PowerShell launcher also supports custom line coordinates. The extension runs from the source checkout and does not change the installed live classifier or HSR exports.

Choose a **new output folder**. Run this example with your recording path.

```powershell
& .\scripts\itc-recognize.ps1 -Video 'D:\Survey\approach.mp4' -Output 'D:\Checks\approach-01' -Line 0.03,0.5,0.97,0.5
```

The four numbers specify the starting and ending x and y coordinates, measured from the top left in fractions of the frame size. The default horizontal line spans the middle of the image. For traffic moving across the screen, try a vertical line such as `-Line 0.5,0.03,0.5,0.97`. Position the line across the actual path of travel. The tracker uses the bottom center of each vehicle box. Use `-PreferSide` to favor wide, unobstructed views for axle review.

The launcher runs the tracker, classifies the selected views and requests a second opinion on commercial vehicles. A separate chassis check asks whether the vehicle is articulated and how many axle positions are visible. The final stage prepares the report. After completion open **review.html** in the chosen folder. A failed run can leave partial evidence. Keep it for diagnosis and use a different folder for a fresh run.

## Verify the evidence

- Read `crossed` as a yes or no flag for a track that crossed the line at least once. The `events` list retains every recorded passage. Check repeated crossings for real return trips, duplicate detections or switches between vehicles. Counts from separately processed clips can overlap at clip boundaries.
- Check the selected crops against the original video. A track can contain up to five time-separated views with 8% padding on each side where the source image allows it. Short tracks may have fewer than three usable observations.
- Treat `observation_gap` (over 0.5 seconds), `position_jump` (center moved farther than the larger box dimension along either axis) and `scale_jump` (width or height changed more than twofold) as prompts to inspect the track. These checks use all confirmed observations. Perspective and occlusion can also trigger a warning.
- Confirm service, body type, axle count and articulation where applicable. Pixels alone cannot establish the maximum gross weight of a box van. Retain the weight evidence before accepting VAN. Keep unclear vehicles UNKNOWN. See [review decisions](WINDOWS_WORKSTATION.md#review-decisions) for the draft class definitions.
- Use a separate, independently counted sample to measure field accuracy. See [field scoring](FIELD_SCORING.md) for the independent passage workflow. A visual suggestion or review page does not confer ITC acceptance.

The `evidence` directory contains the original model output and source hash. The `tracks` files link each local track ID to the source frame numbers, timestamps, bounding boxes and JPEG checksums in `crops`. The `quality` files associate each track with continuity warnings. The `predictions`, `commercial` and `chassis-views` files retain the additional model outputs. Preserve the whole folder with its source recording.

## Interpret the results

Each row represents a confirmed track in one clip. Review repeated tracks and switches separately. The coordinates of the line affect which tracks count as crossings. They have no effect on how many physical vehicles the detector may have missed.

- `itc_auto` is the first-pass field result. `prediction` is the visual proposal after inspecting up to five views. A van proposal is conditional on gross weight. Commercial checks use at most three sufficiently separated images and two questions about the truck chassis. View scores are internal decision aids, not calibrated probabilities.
- `manual_review` is the union of classification and tracking checks. Count each row once. `reviewed_output` withholds unresolved proposals as UNKNOWN. It is the automatic result after checks, without any human approval. Use `manual-review.csv` and `review.html` to inspect exceptions. A track may have a sensible class prediction but still need a tracking check.
- The wheel detector needs at least two unobstructed, time-separated views with consistent hub positions before it can support an automatic truck class. A visually inferred configuration without those detections stays in review. The van rule requires a verified maximum gross mass of 3,500 kg or less and suitable body evidence. Do not estimate this mass from size.
- A short clip with no visual references has no per-class accuracy. `blind-template.csv` is an empty track list for independent comparison. Preserve the original outputs when re-running the report. The optional `--visual` files have columns `id,visual,notes` with one assignment per track. A note containing “switch” marks an identity problem. Use VAN_LIKE, TRUCK_UNCLEAR, UNCLEAR, OTHER and NON_VEHICLE when a detailed reference is unsupported. The visual comparison excludes those categories, unverified van weights and switches. Treat it as developmental evidence. The report can add review flags based on discrepancies after all model decisions are frozen.

To recheck weight evidence, make an independent CSV with headers `id,source_sha256,gross_kg,reference`. Use the source digest and track ID in the export, an integer gross mass in kilograms and the reviewer's supporting record identifier. Run this command on a copy of the results, including the prior `--visual` files if applicable. A new report replaces generated summaries, CSV results and HTML inside that copy.

```powershell
& $python -B -I -S scripts/run-python.py --venv backend/.venv -- scripts/itc-report.py --input .\output\review-copy --weights .\verified-weights.csv
```

These checks do not authenticate the evidence. Reconcile important changes with the original recordings and the supervisor before updating the field ledger.
