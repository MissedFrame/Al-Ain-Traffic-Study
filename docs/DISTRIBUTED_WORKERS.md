# Distributed field analysis

The recorder owns the archive and catalog. Each worker processes one closed main-stream segment at a time. Workers run in parallel across cameras. The controller keeps successive segments for one camera in archive order. This path uses the [field camera configuration](FIELD_CAMERAS.md) and the [HSR production profile](HSR_CAPACITY.md). Standalone Review Studio imports use a separate pipeline.

## Select the machines

The default remains a single local worker. It needs no SSH connection or GPU inventory probe. For a distributed deployment use a dedicated worker computer with one NVIDIA GPU per node. Use one controller for the fleet. A pool can include the controller's own GPU, or the controller can handle recording and monitoring only.

1. Drain analysis, back up the field home and stop the field service between shifts. Update the controller and all workers together. The distributed startup handshake now requires protocol 2 and matching source and model revisions.
2. Install matching inference environments and weights on each node. Use the locked `vision-openvino` Python environment for production, the dedicated UVH-26 child environment for classification and the project runtime launcher. Check `nvidia-smi --query-gpu=uuid --format=csv,noheader` under the account that will launch the worker. It must return one valid GPU UUID. The same check applies to a controller that combines local and remote inference. A controller used solely for recording and dispatch needs no NVIDIA GPU.
3. Configure a host-key-pinned SSH alias with noninteractive authentication for each authorized worker. On each node provision the command `alain-field-worker` for that SSH account. It must execute `scripts/field-node.py` in the selected environment, leave binary stdin and stdout untouched and direct diagnostics to stderr. For example, this is the command a Windows worker wrapper can run from its project directory.

   ```bat
   @.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe -I -S scripts\run-python.py --venv vision-openvino\.venv -- scripts\field-node.py
   ```

4. Add the following fields to the existing private `cameras.json`. Replace the aliases with the provisioned names. Keep the camera definitions, geometry and archive location. Set `local_worker` to true only to include the controller as an additional inference node.

   ```json
   {
     "local_worker": false,
     "capacity_profile": true,
     "workers": [
       {"worker_id": "north", "ssh_alias": "survey-worker-a"},
       {"worker_id": "south", "ssh_alias": "survey-worker-b"}
     ]
   }
   ```

5. Check the field and HSR configurations, then restart the field service and dashboard. Run a short trial with approved footage. Enabling remote workers sends sealed video, job metadata and any needed tracking snapshot to those machines. The controller retains the original recording. Each endpoint writes the transferred video to a temporary directory for processing and removes it on normal completion. Check for residual temporary files after an abrupt machine shutdown.

## Interpret the worker pool

Before loading a remote model the worker reports a GPU identity derived from its physical UUID and a random value shared only for the controller run. The controller refuses a second claim on the same GPU, including an SSH alias pointing back to a locally enabled GPU. Missing or ambiguous device information blocks remote admission. The worker status omits the hardware identifier and SSH alias. This check covers one trusted controller pool. Keep one deployment per node and avoid running other inference systems there.

| Camera analysis field | Meaning |
| --- | --- |
| `worker_pool_size` | Number of configured worker processes, including local inference if enabled. |
| `worker_pool_online` | Workers with loaded models. Cold or warming workers are excluded. |
| `worker_pool_unavailable` | Workers in a retry delay or suspended after repeated failures. |
| `worker_camera_count` | Enabled cameras sharing this camera's worker. |
| `worker_processing_fps` | Total frames divided by total dispatch time for up to 12 successful segments across that worker. Includes upload and result transfer. Resets when the worker closes. |

A shared worker reports the same rate on all its cameras. Count each worker once. Check pending video duration and the oldest pending segment over a sustained window to see whether the pool is keeping up. The dispatch rate excludes idle periods, model startup, queueing and catalog commits. A short trial cannot establish sustained capacity or label accuracy.

## Recover from an outage

If a worker disconnects, the controller releases its camera assignments. Healthy peers can service pending segments. An interrupted transfer may require another inference attempt. The controller leases one segment per camera and verifies the response, checksum and catalog position before committing the result. In production a contiguous successor resumes from the last compatible tracking checkpoint. A missing or invalid announced checkpoint leaves the job pending for investigation.

After a ten-second retry delay a returning worker can warm up while a peer continues processing. Capacity scheduling then moves complete cameras between jobs when this reduces the estimated load imbalance. It skips any camera with a current lease. After three consecutive failures the affected worker is suspended. Resolve the connection, device or model problem, inspect `analysis.log`, then issue a fresh analysis request. Recording and the archive remain under the controller's ownership.

## Verify in isolation

From the project root, use the first command below for the CPU-only regression suite. The second command runs an optional short two-camera pilot on one idle GPU using the worker transport locally. It creates a separate pilot home. The reserved alias `loopback` exercises the protocol without SSH.

```powershell
$python = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
$backend = @("-I", "-S", "scripts/run-python.py", "--venv", "backend/.venv", "--")
& $python @backend -m unittest discover -s backend/tests -p "test_field_distributed.py"
& $python @backend scripts/field-pilot.py --levels 2 --seconds 5 --analysis --loopback-worker
```

For commissioning, use two independent machines and a disposable archive. Verify distinct worker IDs, then interrupt one worker between segments. Confirm the queue drains on its peer, the tracking session continues on contiguous files, and assignments rebalance after recovery. Repeat with real network traffic and the target number of native camera feeds. The mock workers and local pilot cannot measure the performance of multiple physical GPUs.
