"""Only local disposable cameras, archives, review decisions and clients are used."""

from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
import csv
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4
import zipfile

from fastapi import FastAPI
from fastapi.testclient import TestClient
from traffic_api.field_api import field_router
from traffic_api.field_media_archive import Archive, iter_segments
from traffic_api.field_store import FieldStore, FieldConfig, blank_analysis
from traffic_api.main import require_local_camera_origin, require_camera_control

BASE = "/api/field/cam01"
ROOT = Path(__file__).resolve().parents[2]


class FieldExportTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.config = FieldConfig.model_validate(
            dict(
                cameras=[
                    dict(
                        camera_id="cam01",
                        name="Practice",
                        main="rtsp://operator:private@192.168.5.1/main",
                        line=[0.0, 0.5, 1.0, 0.5],
                    )
                ]
            )
        )
        (self.home / "cameras.json").write_text(self.config.model_dump_json())
        self.store = FieldStore(self.home)
        self.store.initialize(self.config)
        self.path = self.config.archive_root(self.home) / "cam01"
        self.path.mkdir(parents=True)
        self.shift = str(uuid4())
        self.sid = str(uuid4())
        app = FastAPI()
        app.include_router(field_router(self.home, require_local_camera_origin, require_camera_control))
        self.client = TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 56601))
        self.addCleanup(self.client.close)
        self.store.publish(
            {"cam01": dict(camera_id="cam01", state="stopped", preview=False, analysis=blank_analysis())}
        )
        self.query = dict(shift_id=self.shift)
        self.intent = dict(
            **self.query, session_id=self.sid, track_id=1, revision=0, label="HV", reviewer="Reviewer A"
        )

    def fixture(self, media=b"fixture"):
        start = datetime(2026, 1, 2, 3, 14, 59, tzinfo=timezone.utc)
        with Archive(self.path, "ffprobe", None) as archive:
            folder = archive.begin(self.shift)
            with archive.db:
                for seq in range(2):
                    source = folder / f"segment-{seq:09}.mp4"
                    source.write_bytes(media)
                    self.last = source
                    archive.db.execute(
                        "INSERT INTO segments VALUES(?,?,?,?,?,?,?)",
                        (
                            archive.epoch,
                            seq,
                            2.0,
                            (start + timedelta(seconds=seq * 2)).isoformat(),
                            hashlib.sha256(media).hexdigest(),
                            source.stat().st_size,
                            source.stat().st_mtime_ns,
                        ),
                    )
                archive.db.execute("UPDATE epochs SET closed=?,reason='disconnected'", (start.isoformat(),))
            archive.gap(-1, "disconnected")
        self.store.add_many(self.config.cameras[0], iter_segments(self.path))
        for seq in range(2):
            row = self.store.next_segment("cam01")
            label = ("LV", "UNKNOWN")[seq]
            out = dict(
                camera_id="cam01",
                session_id=self.sid,
                epoch=row["epoch"],
                sequence=seq,
                session_started_at=start.isoformat(),
                frames=2,
                session_frames=2 * (seq + 1),
                uvh_samples=1,
                session_uvh_samples=seq + 1,
                tracks=1,
                counts={label: 1},
                crossings=1,
                tracks_detail=[
                    dict(
                        track_id=1,
                        study_class=label,
                        reason="conflict",
                        first_frame=1,
                        last_frame=seq * 2 + 2,
                        supporting_views=2,
                        crossings=1,
                    )
                ],
                events=[]
                if seq
                else [
                    dict(
                        track_id=1,
                        elapsed_us=1_200_000,
                        crossing_index=1,
                        direction="negative_to_positive",
                        study_class=label,
                    )
                ],
                review_candidates=[]
                if not seq
                else [dict(track_id=1, conflict=True, frames=[dict(frame_id=3, box=[0.1, 0.15, 0.7, 0.9])])],
            )
            self.store.finish(row, result=out)

    def get(self, name):
        return self.client.get(BASE + "/" + name, params=self.query)

    def test_three_wheeler_keeps_its_own_review_and_export_class(self):
        self.fixture()
        review = self.client.post(BASE + "/review", json=dict(self.intent, label="3W"))
        self.assertEqual(review.status_code, 200)
        page = self.get("review").json()
        self.assertEqual(page["crossing_classes"], {"3W": 1})
        self.assertEqual(page["itc_crossing_classes"], {"UNKNOWN": 1})
        with zipfile.ZipFile(BytesIO(self.get("package").content)) as package:
            for name in ("events.csv", "directional_15min.csv"):
                (row,) = csv.DictReader(StringIO(package.read(name).decode()))
                self.assertEqual(row["effective_class"], "3W")
                (detailed,) = csv.DictReader(StringIO(package.read("itc_" + name).decode()))
                self.assertEqual(detailed["effective_class"], "UNKNOWN")
            manifest = json.loads(package.read("manifest.json"))
            self.assertEqual(manifest["classes_after_review"], {"3W": 1})
            self.assertEqual(manifest["itc_track_classes"], {"UNKNOWN": 1})
            self.assertNotIn("3W", manifest["itc_codes"])
        self.assertEqual(json.loads(self.get("export").text.splitlines()[-1])["result"]["counts"], {"UNKNOWN": 1})

    def test_closeout_has_latest_revisions_and_gap_evidence(self):
        self.fixture()
        self.assertEqual(self.get("shifts").json()["items"][0]["segments"], 2)
        page = self.get("review").json()
        self.assertEqual(page["crossing_classes"], {"UNKNOWN": 1})
        self.assertEqual(page["items"][0]["frame_index"], 0)
        self.assertEqual(page["items"][0]["conflict"], 1)
        self.assertEqual(self.client.post(BASE + "/review", json=self.intent).status_code, 200)
        self.assertEqual(self.client.post(BASE + "/review", json=self.intent).status_code, 409)
        self.assertEqual(self.get("review").json()["crossing_classes"], {"HV": 1})
        self.assertEqual(
            self.client.post(BASE + "/review", json=dict(self.intent, revision=1, label="MV")).status_code,
            200,
        )
        reply = self.get("package")
        self.assertEqual(reply.status_code, 200, repr(reply.content[:200]))
        with zipfile.ZipFile(BytesIO(reply.content)) as z:
            manifest = json.loads(z.read("manifest.json"))
            self.assertEqual(manifest["coverage"]["gaps"][0]["reason"], "disconnected")
            self.assertEqual(manifest["files"]["reviews.csv"]["rows"], 2)
            self.assertFalse(manifest["field_accepted"])
            for name, record in manifest["files"].items():
                payload = z.read(name)
                self.assertNotIn(b"rtsp://", payload)
                self.assertNotIn(b"private", payload)
                self.assertEqual(hashlib.sha256(payload).hexdigest(), record["sha256"])
            (event,) = csv.DictReader(StringIO(z.read("events.csv").decode()))
            self.assertEqual(
                (event["automatic_class"], event["effective_class"], event["revision"]),
                ("UNKNOWN", "MV", "2"),
            )
            (cell,) = csv.DictReader(StringIO(z.read("directional_15min.csv").decode()))
            self.assertEqual(cell["interval_start_dubai"], "2026-01-02T07:15:00+04:00")
            self.assertEqual((cell["direction"], cell["crossings"]), ("negative_to_positive", "1"))
        raw = self.get("export")
        self.assertEqual(raw.headers["content-length"], str(len(raw.content)))
        self.assertEqual(json.loads(raw.text.splitlines()[-1])["result"]["counts"], {"UNKNOWN": 1})

    def test_legacy_review_ledger_preserves_history_through_first_detailed_decision(self):
        from contextlib import closing

        self.fixture()
        path = self.home / "reviews.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE decisions(camera TEXT, shift TEXT, session TEXT, track INTEGER,
                   revision INTEGER, label TEXT, reviewer TEXT, saved TEXT, source TEXT,
                   PRIMARY KEY(camera,shift,session,track,revision))""")
            db.execute("INSERT INTO decisions VALUES(?,?,?,?,?,?,?,?,?)",
                       ("cam01", self.shift, self.sid, 1, 1, "HV", "Old reviewer", "2026-01-02T09:00:00Z",
                        hashlib.sha256(b"fixture").hexdigest()))
        self.assertEqual(self.get("review").json()["itc_crossing_classes"], {"UNKNOWN": 1})
        decision = dict(self.intent, revision=1, label="ARTIC3PLUS", reviewer_evidence="Frame reference A3")
        self.assertEqual(self.client.post(BASE + "/review", json=decision).status_code, 200)
        self.assertEqual(self.get("review").json()["itc_crossing_classes"], {"ARTIC3PLUS": 1})
        with zipfile.ZipFile(BytesIO(self.get("package").content)) as z:
            rows = list(csv.DictReader(StringIO(z.read("reviews.csv").decode())))
            self.assertEqual([(r["decision"], r["reviewer_evidence"]) for r in rows],
                             [("HV", ""), ("ARTIC3PLUS", "Frame reference A3")])

    def test_conflicting_prior_evidence_withholds_detailed_crossing_until_review(self):
        from study_classification.itc import detail

        self.fixture()
        with self.store.db() as db:
            for seq, raw in db.execute("SELECT seq,result FROM segments ORDER BY seq").fetchall():
                result = json.loads(raw)
                result.update(counts={"HV": 1}, review_candidates=[])
                vehicle = detail("HV", 3, {"Bus": 3} if seq else {"Bus": 2, "Truck": 1})
                result["tracks_detail"][0].update(study_class="HV", reason="consistent_track_votes",
                                                  supporting_views=3, **vehicle)
                db.execute("UPDATE segments SET result=? WHERE seq=?", (json.dumps(result), seq))
        with zipfile.ZipFile(BytesIO(self.get("package").content)) as z:
            event, = csv.DictReader(StringIO(z.read("itc_events.csv").decode()))
            self.assertEqual((event["automatic_class"], event["effective_class"]), ("UNKNOWN", "UNKNOWN"))
        self.assertEqual(self.client.post(BASE + "/review", json=dict(self.intent, label="BUS")).status_code, 200)
        self.assertEqual(self.get("review").json()["itc_crossing_classes"], {"BUS": 1})

    def test_separate_shift_and_recovery_coverage(self):
        from uuid import uuid5, NAMESPACE_URL

        self.fixture()
        other = str(uuid4())
        recovered = str(uuid5(NAMESPACE_URL, "test-field-recovery"))
        with Archive(self.path, "ffprobe", None) as archive:
            previous = archive.db.execute("SELECT id FROM epochs").fetchone()[0]
            with archive.db:
                archive.db.execute("""CREATE TABLE field_backfills(
                    epoch TEXT PRIMARY KEY,camera_id TEXT,previous_epoch TEXT,next_epoch TEXT,started TEXT,
                    ended TEXT,sha256 TEXT,manifest_sha256 TEXT,imported TEXT)""")
                archive.db.execute(
                    "INSERT INTO field_backfills VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        recovered,
                        "cam01",
                        previous,
                        "next",
                        "2026-01-02T03:15:05+00:00",
                        "2026-01-02T03:15:06+00:00",
                        hashlib.sha256(b"restored").hexdigest(),
                        "d" * 64,
                        "2026-01-05T01:20:00+00:00",
                    ),
                )
                for sid, epoch in ((other, str(uuid4())), (self.shift, recovered)):
                    path = self.path / epoch / "segment-000000000.mp4"
                    path.parent.mkdir()
                    path.write_bytes(b"restored")
                    archive.db.execute(
                        "INSERT INTO epochs(id,opened,closed,shift_id) VALUES(?1,?2,?2,?3)",
                        (epoch, "2026-01-02T05:00:00+00:00", sid),
                    )
                    archive.db.execute(
                        "INSERT INTO segments VALUES(?,?,?,?,?,?,?)",
                        (
                            epoch,
                            0,
                            1.0,
                            "2026-01-02T03:15:05+00:00",
                            hashlib.sha256(b"restored").hexdigest(),
                            8,
                            path.stat().st_mtime_ns,
                        ),
                    )
        self.store.add_many(self.config.cameras[0], iter_segments(self.path))
        with self.store.db() as db:
            row = db.execute("SELECT * FROM segments WHERE epoch=?", (recovered,)).fetchone()
        self.store.finish(
            row,
            result=dict(
                camera_id="cam01",
                session_id=str(uuid4()),
                epoch=recovered,
                sequence=0,
                frames=1,
                session_frames=1,
                tracks=0,
                counts={},
                crossings=0,
                tracks_detail=[],
                events=[],
            ),
        )
        self.assertEqual(self.client.get(BASE + "/package", params={"shift_id": other}).status_code, 409)
        with zipfile.ZipFile(BytesIO(self.get("package").content)) as z:
            m = json.loads(z.read("manifest.json"))
            self.assertEqual(m["coverage"]["segments"], 3)
            self.assertEqual(len(m["coverage"]["gaps"]), 1)
            self.assertEqual(m["coverage"]["backfills"][0]["manifest_sha256"], "d" * 64)
            self.assertEqual(len(m["coverage"]["uncovered_over_250ms"]), 1)
            self.assertIn(b"backfill", z.read("segments.csv"))

    def test_prevent_cross_origin_and_wrong_scope_changes(self):
        self.fixture()
        for name in ("review", "package", "shifts", "export"):
            self.assertEqual(
                self.client.get(
                    BASE + "/" + name, params=self.query, headers={"Origin": "http://other.invalid"}
                ).status_code,
                403,
            )
        self.assertEqual(
            self.client.post(
                BASE + "/review", json=self.intent, headers={"Origin": "http://other.invalid"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(BASE + "/review", json=dict(self.intent, session_id="other")).status_code, 409
        )
        self.assertEqual(
            self.client.post(BASE + "/review", json=dict(self.intent, label="X")).status_code, 422
        )
        self.assertEqual(self.client.get(BASE + "/package?shift_id=other").status_code, 409)
        self.assertFalse((self.home / "reviews.sqlite3").exists())

    def test_mutated_or_unfinished_media_cannot_close(self):
        self.fixture()
        with self.store.db() as db:
            db.execute("UPDATE segments SET state='queued' WHERE seq=1")
        self.assertEqual(self.get("package").status_code, 409)
        self.assertEqual(self.get("export").status_code, 200)
        with self.store.db() as db:
            db.execute("UPDATE segments SET state='done'")
            db.execute("UPDATE controls SET until=9999999999")
        self.assertEqual(self.get("package").status_code, 409)
        with self.store.db() as db:
            db.execute("UPDATE controls SET until=0")
        self.last.write_bytes(b"changed size")
        self.assertEqual(self.get("package").status_code, 409)

    def test_provisional_does_not_pin_reader_while_download_is_open(self):
        from traffic_api.field_export import provisional

        self.fixture()
        with self.store.db() as db, provisional(self.home, "cam01") as download:
            self.assertTrue(download.read(1))
            for i in range(1, 8):
                with db:
                    db.execute("UPDATE service SET updated=?", (i,))
            _, log, flushed = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            self.assertEqual(log, flushed)

    def test_actual_review_frame_and_digest_gate(self):
        ffmpeg = ROOT / ".toolchain/ffmpeg/bin/ffmpeg.exe"
        if not ffmpeg.is_file():
            self.skipTest("Local FFmpeg unavailable")
        clip = self.home / "synthetic.mp4"
        subprocess.run(
            [
                str(ffmpeg),
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-f",
                "lavfi",
                "-i",
                "color=blue:s=320x180:r=1",
                "-frames:v",
                "2",
                "-c:v",
                "libx264",
                str(clip),
            ],
            check=True,
            timeout=20,
        )
        self.fixture(clip.read_bytes())
        params = dict(**self.query, session_id=self.sid, track_id=1)
        reply = self.client.get(BASE + "/review/frame", params=params)
        self.assertTrue(reply.content.startswith(b"\xff\xd8"), repr(reply.content[:200]))
        self.last.write_bytes(b"invalid")
        self.assertEqual(self.client.get(BASE + "/review/frame", params=params).status_code, 409)
