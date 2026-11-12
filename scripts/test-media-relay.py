"""Local relay smoke test: generated CPU video only, never USB or inference.

Requires the foreground relay launcher and API already running. No DB writes,
recordings, installations, policy changes or automatic relay/camera startup.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import time
from urllib.request import urlopen


def get_json(url):
    with urlopen(url, timeout=3) as response:
        return json.load(response)


def stopped_cpu(status):
    for name in ("camera", "analysis"):
        assert status[name]["state"] == "stopped", f"{name} is not stopped"
        assert status[name]["desired_running"] is False, f"{name} start requested"
        assert status[name]["pid"] is None, f"{name} owns a process"
    assert status["analysis"]["requested_device"] == "cpu"
    assert status["relay"]["status"] == "ok"
    assert status["persistence"]["pending"] == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise SystemExit("Existing FFmpeg is required; nothing was installed.")
    args.output.mkdir(parents=True, exist_ok=True)
    status_url = "http://127.0.0.1:8000/api/system/status"
    path_url = "http://127.0.0.1:9997/v3/paths/list"
    rtsp = "rtsp://127.0.0.1:8554/alain-camera-01"
    hls = "http://127.0.0.1:8888/alain-camera-01/index.m3u8"
    result = {"started_at": datetime.now(timezone.utc).isoformat(),
              "source": "CPU lavfi testsrc2, 1280x720, 30fps, libx264, no audio"}
    result["before"] = get_json(status_url)
    stopped_cpu(result["before"])
    paths = get_json(path_url)
    assert not any(item.get("ready") or item.get("available") for item in paths["items"]), "An existing publisher is active; refusing to interfere."
    publisher_command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-re", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30", "-an",
        "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", "-tune",
        "zerolatency", "-pix_fmt", "yuv420p", "-g", "30", "-t", "30",
        "-rtsp_transport", "tcp", "-f", "rtsp", rtsp]
    error_path = args.output / "publisher.stderr.log"
    with error_path.open("wb") as error_log:
        publisher = subprocess.Popen(publisher_command, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=error_log)
        try:
            for _ in range(40):
                if publisher.poll() is not None:
                    raise RuntimeError(f"Publisher exited early: {error_path.read_text(errors='replace')}")
                paths = get_json(path_url)
                if any(item.get("name") == "alain-camera-01" and (item.get("ready") or item.get("available")) for item in paths["items"]):
                    break
                time.sleep(0.25)
            else:
                raise RuntimeError("RTSP publisher did not become ready")
            result["while_publishing"] = paths
            stopped_cpu(get_json(status_url))

            def decode(kind, url):
                command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                           "-hwaccel", "none"]
                if kind == "rtsp":
                    command += ["-rtsp_transport", "tcp"]
                command += ["-i", url, "-map", "0:v:0", "-an", "-frames:v", "90",
                            "-f", "null", "-", "-progress", "pipe:1", "-nostats"]
                started = time.perf_counter()
                completed = subprocess.run(command, capture_output=True, text=True, timeout=20)
                (args.output / f"{kind}.progress.log").write_text(completed.stdout, encoding="utf-8")
                (args.output / f"{kind}.stderr.log").write_text(completed.stderr, encoding="utf-8")
                assert completed.returncode == 0, f"{kind} decode failed: {completed.stderr}"
                frames = [int(line.split("=", 1)[1]) for line in completed.stdout.splitlines() if line.startswith("frame=")]
                assert frames and frames[-1] == 90, f"{kind} did not decode 90 frames"
                return {"decoded_frames": frames[-1], "returncode": completed.returncode,
                        "elapsed_seconds": round(time.perf_counter() - started, 3),
                        "hardware_acceleration": "none"}

            with ThreadPoolExecutor(max_workers=2) as pool:
                tasks = {kind: pool.submit(decode, kind, url) for kind, url in (("rtsp", rtsp), ("hls", hls))}
                result["readers"] = {kind: task.result() for kind, task in tasks.items()}
            publisher.wait(timeout=35)
            assert publisher.returncode == 0, error_path.read_text(errors="replace")
            result["publisher_returncode"] = publisher.returncode
        finally:
            if publisher.poll() is None:
                publisher.terminate()
                try:
                    publisher.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    publisher.kill()
                    publisher.wait(timeout=5)
    for _ in range(40):
        paths = get_json(path_url)
        if not any(item.get("ready") or item.get("available") for item in paths["items"]):
            break
        time.sleep(0.25)
    else:
        raise RuntimeError("Stream remained ready after publisher exit")
    result["after_paths"] = paths
    result["after"] = get_json(status_url)
    stopped_cpu(result["after"])
    assert result["after"]["stream"]["ready"] is False
    result["passed"] = True
    result["completed_at"] = datetime.now(timezone.utc).isoformat()
    (args.output / "transport-smoke.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({"passed": True, "readers": result["readers"],
                      "camera": result["after"]["camera"]["state"],
                      "analysis": result["after"]["analysis"]["state"]}, indent=2))


if __name__ == "__main__":
    main()
