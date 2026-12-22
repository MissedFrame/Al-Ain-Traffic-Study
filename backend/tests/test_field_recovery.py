"""Offline tests with private temporary field catalogs. No camera or service is started."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import UUID

from traffic_api import field_recovery as recovery
from traffic_api.field_media_archive import Archive, iter_backfills, iter_gaps
from traffic_api.field_recorder import FieldRecorder
from traffic_api.field_store import FieldStore, camera_identity, load_config
from traffic_api.study_recorder import _lock


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.directory = self.home / "recordings/cam01"
        self.directory.mkdir(parents=True)
        self.config = self.home / "cameras.json"
        self.config.write_text(
            json.dumps(
                dict(
                    reserve_gib=1,
                    cameras=[dict(camera_id="cam01", name="Test", main="rtsp://127.0.0.1:19444/unit-test")],
                )
            )
        )
        self.store = FieldStore(self.home)
        self.store.initialize(load_config(self.home))
        self.manifest = self.home / "staging/manifest.json"
        self.manifest.parent.mkdir()
        self.recorder = FieldRecorder(self.directory.parent)
        self.addCleanup(self.recorder.close)
        self.identity = camera_identity(load_config(self.home).cameras[0])
        self.shift = "00000000-1111-4222-a333-444444444444"
        self.before = self.capture(0, "disconnected")
        self.after = self.capture(12, "stopped")
        self.stub = self.enterContext(patch.object(recovery, "_probe", return_value=(2.0, False)))

    def db(self):
        return closing(sqlite3.connect(self.directory / "archive.sqlite3"))

    def capture(self, seconds, reason):
        with Archive(self.directory, "ffprobe", lambda _: None, identity=self.identity) as archive:
            folder = archive.begin(self.shift)
            archive.anchor(f"2090-01-01T12:00:{seconds:02d}+00:00")
            part = folder / "segment-000000000.mp4.part"
            part.write_bytes(f"live at {seconds}".encode())
            (folder / "segments.csv").write_text(part.name + ",0,2\n")
            with patch("traffic_api.field_media_archive._probe", return_value=(2.0, False, 0.0)):
                archive.finish(reason)
            return archive.epoch

    def clip(self, seconds, data=None):
        path = self.manifest.parent / f"clip{seconds}.mp4"
        path.write_bytes(data or f"staged at {seconds}".encode())
        return dict(
            file=path.name,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            started_at=f"2090-01-01T12:00:{seconds:02d}Z",
        )

    def submit(self, *clips, apply=True, camera="cam01", **kwargs):
        self.manifest.write_text(json.dumps(dict(schema_version=1, camera_id=camera, clips=clips)))
        return recovery.backfill(self.home, self.manifest, apply=apply, **kwargs)

    def segments(self):
        return list(self.recorder.iter_segments("cam01"))

    def test_preview_apply_idempotent_replay_provenance_and_gap_preserved(self):
        original = self.segments()
        first, second = self.clip(2), self.clip(4)
        preview = self.submit(second, first, apply=False)
        self.assertEqual(preview["mode"], "preview")
        self.assertEqual(self.segments(), original)
        self.assertFalse((self.directory / preview["clips"][0]["epoch"]).exists())
        committed = self.submit(second, first)
        self.assertEqual(committed["clips"], preview["clips"])
        self.assertEqual([r["sha256"] for r in committed["clips"]], [first["sha256"], second["sha256"]])
        epochs = [row["epoch"] for row in committed["clips"]]
        self.assertTrue(all(UUID(e).version == 5 for e in epochs))
        gaps = recovery.list_gaps(self.home, "cam01")
        self.assertEqual(
            gaps,
            [
                dict(
                    previous_epoch=self.before,
                    next_epoch=self.after,
                    start="2090-01-01T12:00:02+00:00",
                    end="2090-01-01T12:00:12+00:00",
                    backfill_epochs=epochs,
                )
            ],
        )
        with self.db() as db:
            digest = hashlib.sha256(self.manifest.read_bytes()).hexdigest()
            self.assertEqual(
                db.execute("SELECT manifest_sha256 FROM field_backfills").fetchall(), [(digest,)] * 2
            )
            self.assertEqual(db.execute("SELECT reason FROM gaps").fetchall(), [("disconnected",)])
        repeat = self.submit(first, second)
        self.assertEqual(repeat["additional_bytes"], 0)
        self.assertTrue(all(row["existing"] for row in repeat["clips"]))
        (self.manifest.parent / first["file"]).write_bytes(b"staging changed")
        self.assertEqual(self.recorder.recover("cam01")["segments"], 4)
        rows = self.segments()
        self.assertEqual(rows[:2], original)
        self.assertEqual([row["sequence"] for row in rows[2:]], [0, 0])
        self.assertEqual(Path(rows[2]["path"]).read_bytes(), b"staged at 2")
        for _ in range(2):
            self.store.add_many(load_config(self.home).cameras[0], self.segments())
        evidence = [json.loads(line) for line in self.store.evidence("cam01")]
        self.assertEqual([row["origin"] for row in evidence], ["live", "live", "backfill", "backfill"])
        self.assertEqual([row["shift_id"] for row in rows], [self.shift] * 4)
        self.assertEqual([row["archive_id"] for row in rows], [1, 2, 3, 4])
        self.assertEqual([row["epoch"] for row in iter_backfills(self.directory)], epochs)
        (gap,) = iter_gaps(self.directory)
        self.assertEqual((gap["shift_id"], gap["reason"]), (self.shift, "disconnected"))

    def test_overlap_outside_gap_duplicate_digest_and_invalid_batch_leave_no_changes(self):
        original = self.segments()
        for batch in (
            [self.clip(1)],
            [self.clip(11)],
            [self.clip(2), self.clip(3)],
            [self.clip(2), self.clip(7, b"staged at 2")],
            [self.clip(5, b"live at 0")],
        ):
            with self.subTest(batch=batch), self.assertRaises(ValueError):
                self.submit(*batch)
            self.assertEqual(self.segments(), original)
        self.submit(self.clip(10))
        with self.assertRaisesRegex(ValueError, "overlaps"):
            self.submit(self.clip(9))
        with self.assertRaisesRegex(ValueError, "digest"):
            self.submit(self.clip(7, b"staged at 10"))

    def test_invalid_manifest_digest_path_timestamp_camera_and_media(self):
        item = self.clip(4)
        for bad in (
            dict(file="../other.mp4"),
            dict(file="//example/share/video.mp4"),
            dict(sha256="0" * 64),
            dict(sha256=123),
            dict(extra=True),
            dict(started_at="2090-01-01T12:00:04"),
            dict(started_at="2090-01-01T12:00:04+03:00"),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.submit({**item, **bad})
        with self.assertRaisesRegex(ValueError, "Unknown field camera"):
            self.submit(item, camera="cam02")
        self.stub.return_value = (2.0, True)
        with self.assertRaisesRegex(ValueError, "discontinuities"):
            self.submit(item)
        self.assertEqual(len(self.segments()), 2)

    def test_reject_owner_config_and_unreconciled_capture(self):
        item = self.clip(6)
        for lock in (self.home, self.directory):
            with _lock(lock), self.assertRaisesRegex(ValueError, "owned"):
                self.submit(item)
        original = self.config.read_text()
        self.config.write_text(original.replace("Test", "Other"))
        with self.assertRaisesRegex(ValueError, "configuration"):
            self.submit(item)
        self.config.write_text(original)
        with Archive(self.directory, "ffprobe", self.fail) as archive:
            archive.begin()
        with self.assertRaisesRegex(ValueError, "Reconcile"):
            self.submit(item)

    def test_stop_not_a_gap_empty_retries_ignored_and_multiple_outages_matched(self):
        before = self.capture(22, "timeout")
        with Archive(self.directory, "ffprobe", self.fail) as archive:
            archive.begin(self.shift)
            archive.finish("disconnected")
        after = self.capture(31, "stopped")
        with self.assertRaisesRegex(ValueError, "one recorded outage"):
            self.submit(self.clip(16))
        result = self.submit(self.clip(24), self.clip(3))
        self.assertEqual(
            [(r["previous_epoch"], r["next_epoch"]) for r in result["clips"]],
            [(self.before, self.after), (before, after)],
        )

    def test_off_shift_and_unassigned_legacy_epochs_cannot_authorize_backfill(self):
        for new_shift in ("another-shift", None):
            with self.subTest(shift_id=new_shift):
                with self.db() as db, db:
                    db.execute("UPDATE epochs SET shift_id=? WHERE id=?", (new_shift, self.after))
                self.assertEqual(recovery.list_gaps(self.home, "cam01"), [])
                with self.assertRaisesRegex(ValueError, "one recorded outage"):
                    self.submit(self.clip(5))

    def test_relay_failure_can_be_recovered_within_same_shift(self):
        self.capture(22, "relay_unavailable")
        self.capture(31, "stopped")
        (clip,) = self.submit(self.clip(25))["clips"]
        self.assertEqual(clip["shift_id"], self.shift)

    def test_wrong_archive_binding_is_rejected_before_copy(self):
        with self.db() as db, db:
            db.execute("UPDATE archive_identity SET camera_identity='other'")
        with self.assertRaisesRegex(ValueError, "identity"):
            self.submit(self.clip(4))
        self.assertEqual(len(self.segments()), 2)

    def test_reserve_rollback_after_copy_retry_and_corruption(self):
        first, second = self.clip(3), self.clip(8)
        with patch.object(shutil, "disk_usage") as usage:
            usage.return_value.free = 1024**3 + 1
            with self.assertRaisesRegex(ValueError, "free space"):
                self.submit(first)
        real_publish = recovery._publish

        def fail_second(directory, clip, source, ffprobe):
            if clip["sha256"] == second["sha256"]:
                raise OSError("interrupted")
            return real_publish(directory, clip, source, ffprobe)

        with patch.object(recovery, "_publish", side_effect=fail_second), self.assertRaises(OSError):
            self.submit(first, second)
        self.assertEqual(len(self.segments()), 2)
        self.submit(first, second)
        self.assertEqual(len(self.segments()), 4)
        Path(self.segments()[-1]["path"]).write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.submit(first, second)

    def test_verify_the_copy_and_deny_modified_provenance_on_reimport(self):
        clip = self.clip(4)
        self.stub.side_effect = [(2.0, False), (2.5, False)]
        with self.assertRaisesRegex(ValueError, "changed"):
            self.submit(clip)
        self.assertEqual(len(self.segments()), 2)
        self.stub.side_effect = None
        self.submit(clip)
        with self.db() as db, db:
            db.execute("UPDATE field_backfills SET camera_id=?", ("cam02",))
        with self.assertRaisesRegex(ValueError, "provenance"):
            self.submit(clip)

    def test_real_h264_and_rejection_of_invalid_mp4(self):
        ffmpeg = recovery.PROBE.with_name("ffmpeg.exe")
        ffmpeg = str(ffmpeg) if ffmpeg.is_file() else shutil.which("ffmpeg")
        probe = str(recovery.PROBE) if recovery.PROBE.is_file() else shutil.which("ffprobe")
        if not ffmpeg or not probe:
            self.skipTest("Local ffmpeg and ffprobe required")
        from traffic_api.field_media_archive import _probe

        self.stub.side_effect = _probe
        with self.assertRaisesRegex(ValueError, "Unreadable"):
            self.submit(self.clip(4), ffprobe=probe)
        path = self.home / "synthetic.mp4"
        subprocess.run(
            [
                ffmpeg,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=160x96:rate=10",
                "-t",
                "2.1",
                "-c:v",
                "libx264",
                "-threads",
                "1",
                "-g",
                "10",
                "-bf",
                "2",
                str(path),
            ],
            check=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        result = self.submit(self.clip(4, path.read_bytes()), ffprobe=probe)
        self.assertAlmostEqual(result["clips"][0]["duration_seconds"], 2.1)
        self.assertEqual(Path(self.segments()[-1]["path"]).read_bytes(), path.read_bytes())
