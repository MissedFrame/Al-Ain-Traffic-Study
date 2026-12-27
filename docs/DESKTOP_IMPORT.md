# Review Studio · standalone MP4 recordings

Use this workflow to analyze an existing recording without a live camera, a survey plan or a camera address. Each imported video has its own data folder. You can open it and return to your original workspace in one window. Existing field campaigns continue independently.

## From a local video to reviewed counts

1. Open **Review Studio** and choose **Import video**. Field operators, survey leads and administrators can import and start analysis. Other authorized viewers see **Video library**.
2. Select an unrotated MP4 with one H.264 video track. On a configured machine, choose the [automatic analysis profile](FIELD_WHEEL_BODY.md) for the camera view, or choose **Basic** for the first pass only. Use **Draw counting line** to select two points. Standard and overhead profiles allow either direction. Dense, time-lapse and aerial recovery snap to a horizontal line from left to right. Side view snaps to a vertical line from top to bottom. **Reset line** restores the centered line for the selected orientation.
3. Choose **Save recording**. Wait for the verified copy to appear in the local library. The app preserves the original and assigns a new ID even when a filename already exists. To correct the line, save another import of the source with the revised line.
4. Choose **Open recording**. Review Studio switches to that recording in the same window. Check the filename, then choose **Analyze video** to start the local worker. Analysis can continue when you leave this page or close the application. Open the recording again to check its progress. On a shared GPU, run one import at a time and check the field workload first.
5. Wait for **Complete**. Review track evidence, inspect crossings and filter for unknown classes. Reviewers and survey leads can save decisions. Survey leads and administrators can export the shift ZIP. Use **Stop idle worker** after processing to release the workspace's independent supervisor. Select **Return to workspace** to revisit the workspace you launched.

## Evidence and limits

- Automatic review runs on a closed, single recording. It can change the crossing total and reduce the number of unidentified vehicles. The completion strip shows counts before and after review, unidentified crossings and stage times. Inspect ambiguous passages before using counts for a survey. Reimport to change the selected analysis profile. Existing results stay intact.
- Each file must fit in one verified archive segment. Limits are 2 GiB, 60,000 frames, at most 4,096 pixels per dimension and 24 hours of duration. At 25 FPS the frame limit is 40 minutes. Decode validation can take longer for high-resolution media. Corruption, interrupted uploads, unsupported codecs, rotated video and discontinuous timestamps can prevent admission.
- Reserve at least twice the source size plus 2 GiB of free space at import. If a file has audio or extra streams, the app retains that source separately and copies the original H.264 video stream to a video-only MP4 for analysis. No audio is analyzed. The file picker sends the selected bytes to the local desktop API. The API cannot import an arbitrary path from a request.
- Clock labels are relative to the import time. They do not establish the real-world capture time. The standalone line supplies crossing counts. Use a commissioned HSR project for movement gates, synchronized survey windows and coverage reports.
- Under the workstation data root, `desktop/imports/<id>/import.json` records the input name, SHA-256 digests, frame count, dimensions, duration and normalized counting line. `recordings/cam01` contains the sealed evidence and index. The app verifies evidence against its digest before opening it. Keep the entire import directory and account registry together in local backups.
- If verification fails, check the source format and available disk space. Reimport from the original when the stored copy is damaged. Keep previous evidence and review history available until a replacement has been verified.

## Repeat the acceptance test

Run `scripts/desktop-import-check.py` through the installed backend Python environment. Supply `--fixtures "<absolute repository root>"` when the two saved clips and reference exports live outside the active installation. Use `--upload-only` for a quick integrity and selection check without GPU inference.

The default test imports the 90-second and 180-second recordings into a fresh private account store, requests analysis through the desktop API, compares the archived production totals and per-track decisions, stops each test worker and verifies Windows playback and the shift ZIP. Each run writes a new folder under `output/desktop-import-checks`. The test uses local pilot recordings and never targets a production project.
