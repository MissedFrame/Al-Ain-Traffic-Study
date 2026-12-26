"""Desktop-only campaign checks. The client selects indices in a specific frozen inventory.
Never accept ledgers or paths over HTTP. The ZIP writer independently verifies the sources.
"""

import json
from collections import Counter
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from . import tmc_export, tmc_jobs
from .field_api import _Download, _prepared
from .field_export import NotReady
from .hsr_project import load_plan
from .tmc_campaign import rollup
from .tmc_source import check, digest

Snapshot = Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")]
Selection = Annotated[str, Query(max_length=8000, pattern=r"^([0-9]{1,7}(,[0-9]{1,7})*)?$")]


def _inventory(home):
    check(
        (home / "hsr.json").is_file(),
        "Open an HSR project to check the eight survey sites. A standalone video has no survey schedule.",
    )
    project, config = load_plan(home)
    check(config, "Assign the video cameras in the survey plan first.")
    frozen = []
    if (home / tmc_jobs.DATABASE).is_file():
        with tmc_jobs.database(home) as db:
            for row in db.execute(
                "SELECT id, camera, shift, revision, created, frozen_digest, context FROM jobs "
                "WHERE status='frozen' ORDER BY camera, shift, created DESC, id"
            ):
                ctx = json.loads(row["context"])
                frozen.append(
                    dict(
                        job_id=row["id"],
                        camera=row["camera"],
                        shift=row["shift"],
                        revision=row["revision"],
                        created=row["created"],
                        seal=row["frozen_digest"],
                        site=ctx.get("site"),
                        start=ctx.get("start"),
                        end=ctx.get("end"),
                        clips=len(ctx.get("clips", [])),
                    )
                )
    frozen.sort(key=lambda r: (r["site"] or "", r["start"] or ""))
    return project, frozen, digest([project.token(config), frozen])


def _selected(home, snapshot, selection):
    project, rows, current = _inventory(home)
    check(current == snapshot, "The survey or frozen drafts changed. Refresh the campaign and check again.")
    indexes = [int(v) for v in selection.split(",")] if selection else []
    check(
        all(0 <= v < len(rows) for v in indexes) and len(set(indexes)) == len(indexes),
        "Choose each listed draft at most once.",
    )
    selected = [rows[i] for i in indexes]
    check(
        len({(r["camera"], r["shift"]) for r in selected}) == len(selected),
        "Choose just one revision per recording.",
    )
    return project, selected


def _summary(result, issues):
    sites = []
    for row in result["sites"]:
        info = row["site"]
        counts = Counter(slot["coverage"] for slot in row["quarters"])
        unresolved = next((q["start"] for q in row["quarters"] if q["coverage"] != "complete"), None)
        sites.append(
            dict(
                id=info["id"],
                reference=info["reference"],
                kind=info["kind"],
                camera=row["camera_id"],
                issue=row["location_issue"],
                first_gap=unresolved,
                expected=row["expected_quarters"],
                complete=row["covered_quarters"],
                missing=counts["missing"],
                duplicate=counts["duplicate"],
                held=counts["held"],
            )
        )
    return dict(
        status=result["status"],
        certified=False,
        expected=result["expected_quarters"],
        complete=result["covered_quarters"],
        sites=sites,
        blockers=result["blockers"],
        field_evidence_gaps=result["field_evidence_gaps"],
        issues=issues,
    )


def inventory(home):
    project, rows, snapshot = _inventory(home)
    return dict(
        project_id=project.project_id,
        name=project.name,
        snapshot=snapshot,
        days=[project.tmc_tuesday, project.tmc_tuesday + timedelta(days=1)],
        extra=project.adr_weekend,
        pilot=bool(project.pilot_start or (home / "run.json").exists()),
        jobs=rows,
        baseline=_summary(rollup(project, []), []),
    )


def review(home, snapshot, selection):
    project, selected = _selected(home, snapshot, selection)
    issues = []

    def ledgers():
        for r in selected:
            try:
                doc = json.loads(tmc_jobs.download(home, r["camera"], r["shift"], r["job_id"], True))
            except NotReady as error:
                raise NotReady(
                    f"{r['site'] or 'Unassigned'} · {r['camera']} · {r['start'] or r['shift']} · "
                    f"draft {r['job_id'][:10]}. {error} Check the recording or deselect this draft."
                ) from None
            check(doc["frozen_digest"] == r["seal"], "A draft changed. Refresh the campaign.")
            for item in doc["itc"]["checks"]:
                if not item["ok"]:
                    issues.append(dict(job_id=r["job_id"], label=item["label"], detail=item["detail"]))
            yield doc

    result = rollup(project, ledgers())
    _selected(home, snapshot, selection)
    return _summary(result, issues)


class _Archive(_Download):
    def __init__(self, folder, path):
        self.folder = folder
        file = path.open("rb")
        try:
            super().__init__(file, path.name, "application/zip", {"Cache-Control": "no-store"})
        except BaseException:
            file.close()
            raise

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.folder.cleanup()


def _archive(home, access, snapshot, selection, media):
    _, selected = _selected(home, snapshot, selection)
    folder = TemporaryDirectory(prefix="tmc-review-")
    try:
        path = Path(folder.name) / ("TMC-review-with-video.zip" if media and selected else "TMC-review.zip")
        tmc_export.package(home, path, [r["job_id"] for r in selected], media)
        _selected(home, snapshot, selection)
        try:
            access.require_permission("export")
        except PermissionError:
            raise HTTPException(403, "Export permission has changed.") from None
        return _Archive(folder, path)
    except BaseException:
        folder.cleanup()
        raise


def campaign_router(home, access):
    router = APIRouter(prefix="/api/field/hsr/tmc")

    @router.get("")
    def list_frozen():
        return _prepared(inventory, home)

    @router.get("/check")
    def check_selection(snapshot: Snapshot, selection: Selection):
        return _prepared(review, home, snapshot, selection)

    @router.get("/package")
    def package_selection(snapshot: Snapshot, selection: Selection, media: bool = False):
        return _prepared(_archive, home, access, snapshot, selection, media)

    return router
