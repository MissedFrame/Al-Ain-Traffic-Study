"""Create a private HSR field template, check readiness, import counts or export a draft."""

import argparse
from contextlib import nullcontext
import csv
import hashlib
from zipfile import ZipFile, BadZipFile
from datetime import date
import json
from pathlib import Path
import shutil
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend/src"), str(ROOT)]

from traffic_api.field_store import field_home
from traffic_api.hsr_project import template, load_plan
from traffic_api.hsr_survey import collect, ingest, package
from traffic_api.hsr_counter import ingest_counter
from traffic_api.field_export import NotReady
from traffic_api.field_workload import transfer
from traffic_api.hsr_video_index import verify_index
from traffic_api.hsr_storage import check_copy, require_export_space, with_storage


def verify(path, *, assessment=False, reference=None, recordings=None):
    """Verify a local handover against its embedded inventory without extracting files."""
    with ZipFile(path) as z:
        if z.getinfo("manifest.json").file_size > 256 * 1024**2:
            raise ValueError("Oversized manifest")
        manifest = json.loads(z.read("manifest.json"))
        names = z.namelist()
        expected = {row["path"] for row in manifest["files"]}
        if (
            len(set(names)) != len(names)
            or len(expected) != len(manifest["files"])
            or "manifest.json" in expected
            or set(names) != expected | {"manifest.json"}
            or not {"survey.xlsx", "ATC.csv", "TMC.csv", "OD.csv", "quality.json", "class-map.json"}
            <= expected
        ):
            raise ValueError("Inconsistent survey inventory")
        for row in manifest["files"]:
            if z.getinfo(row["path"]).file_size != row["size_bytes"]:
                raise ValueError("Incorrect member size")
            with z.open(row["path"]) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != row["sha256"]:
                    raise ValueError("Incorrect member checksum")
        details = {}
        if "video_index" in manifest:
            details["video_index"] = verify_index(z, manifest, recordings)
            details["originals_rechecked"] = recordings is not None
        elif recordings is not None:
            raise ValueError("This draft has no verified video index")
        if assessment:
            from traffic_api.hsr_assess import assess
            return assess(z, reference)
        return dict(
            project=manifest["project_id"],
            verified_members=len(expected),
            raw_video_files=manifest["raw_video_files"],
            **details,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("init", "check", "import", "export"):
        cmd = commands.add_parser(action)
        cmd.add_argument("--home", type=Path, required=action == "init", default=field_home(ROOT))
        if action == "init":
            cmd.add_argument("--monday", type=date.fromisoformat, required=True)
        if action == "check":
            cmd.add_argument("--destination", type=Path, help="Proposed new ZIP path for per-volume planning")
        if action == "import":
            cmd.add_argument("--link", required=True)
            cmd.add_argument("--csv", type=Path, required=True)
            cmd.add_argument("--profile", type=Path, help="Counter CSV mapping and clock metadata (JSON)")
            cmd.add_argument("--native", type=Path, help="Original device file for a profiled import")
        if action == "export":
            cmd.add_argument("--destination", type=Path, required=True)
            mode = cmd.add_mutually_exclusive_group()
            mode.add_argument("--media", action="store_true", help="Embed all selected MP4s")
            mode.add_argument("--index", action="store_true", help="Verify MP4s and include their index only")
    verification = commands.add_parser("verify")
    verification.add_argument("--zip", required=True, type=Path)
    verification.add_argument("--recordings", type=Path, help="Recheck originals under this local archive root")
    assessment = commands.add_parser("assess", help="Reconcile workbook, scope, class counts and raw evidence")
    assessment.add_argument("--zip", required=True, type=Path)
    assessment.add_argument("--reference", type=Path, help="Project-specific header and class reference JSON")
    assessment.add_argument("--report", type=Path, help="Create a new JSON report without replacing existing files")
    assessment.add_argument("--require-ready", action="store_true",
                            help="Exit 1 if any internal check or full reference comparison is outstanding")
    args = parser.parse_args()
    if args.action == "assess":
        try:
            reference = None
            if args.reference:
                with args.reference.open("rb") as stream:
                    reference = stream.read(1024**2 + 1)
                if len(reference) > 1024**2:
                    parser.error("Reference exceeds 1 MiB")
            result = verify(args.zip, assessment=True, reference=reference)
            report = json.dumps(result, indent=2)
            if args.report:
                with args.report.open("x", encoding="utf-8") as target:
                    target.write(report + "\n")
            print(report)
            if result["specification"] and not result["specification"]["matched"]:
                parser.exit(1, "Reference differences found. See the draft report.\n")
            if args.require_ready and not result.get("checks_complete"):
                parser.exit(1, "Internal checks remain open. See the draft report.\n")
        except FileExistsError:
            parser.error("Choose a new report path.")
        except (ValueError, TypeError, KeyError, OSError, BadZipFile, RuntimeError, csv.Error) as exc:
            parser.error(f"Cannot reconcile this package and reference. {exc}")
        return
    if args.action == "verify":
        try:
            with transfer() if args.recordings else nullcontext():
                checked = verify(args.zip, recordings=args.recordings)
            print(json.dumps(checked, indent=2))
        except (ValueError, TypeError, KeyError, OSError, BadZipFile, RuntimeError):
            parser.error("File unavailable or inconsistent with the survey manifest.")
        return
    home = args.home.absolute()
    if home.resolve() != home:
        parser.error("Use an absolute local folder without links.")
    try:
        if args.action == "init":
            plan, config = template(args.monday)
            home.mkdir(parents=True, exist_ok=False)
            for name, item in (("hsr", plan), ("cameras", config)):
                (home / f"{name}.json").write_text(item.model_dump_json(indent=2), encoding="utf-8")
            (home / "tube-header.csv").write_text(
                "link_id,start_local,direction,vehicle_class,count\n", encoding="utf-8"
            )
            print("Created a disarmed template in", home)
            print(
                "Replace all example geometry and sources. Confirm dates, clocks, site assignments and class mappings."
            )
        elif args.action == "check":
            plan, config = load_plan(home)
            status, _ = collect(home, plan, config)
            with_storage(status, home, plan, config, args.destination)
            print(json.dumps(dict(**status, readiness_issues=plan.problems(config)), indent=2))
        elif args.action == "import":
            with args.csv.open("rb") as stream:
                data = stream.read(32 * 1024**2 + 1)
            if args.native and not args.profile:
                parser.error("--native requires --profile")
            if args.profile:
                with args.profile.open("rb") as stream:
                    profile = stream.read(65537)
                original = None
                if args.native:
                    with args.native.open("rb") as stream:
                        original = stream.read(32 * 1024**2 + 1)
                result = ingest_counter(home, args.link, data, args.csv.name, profile, native=original,
                                        native_name=args.native.name if args.native else None)
            else:
                result = ingest(home, args.link, data, args.csv.name)
            print(json.dumps(result))
        else:
            plan, config = load_plan(home)
            if args.destination.exists():
                raise FileExistsError
            require_export_space(home, plan, config, args.media, args.destination, index=args.index)
            with package(home, args.media, index=args.index) as archive:
                check_copy(archive, home, config, args.destination)
                with args.destination.open("xb") as target:
                    shutil.copyfileobj(archive, target, 1024**2)
            if args.index:
                print("Verified video index only. Keep the original MP4 files in their archive.")
            print("Created provisional survey package", args.destination)
    except NotReady as exc:
        parser.error(str(exc))
    except FileExistsError:
        parser.error("Choose a new folder or export filename. Existing data was left in place.")
    except (ValueError, OSError, sqlite3.Error, KeyError, OverflowError) as exc:
        parser.error(f"Check project settings, available space and evidence. {type(exc).__name__}")


if __name__ == "__main__":
    main()
