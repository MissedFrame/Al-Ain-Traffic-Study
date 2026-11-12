"""Explicit local offline trace-to-draft import; no capture or inference."""
from pathlib import Path
from fastapi import APIRouter,Depends,HTTPException,Request
from starlette.concurrency import run_in_threadpool
from study_tools.contracts import canonical
from traffic_api.study_api import payload
from traffic_api.study_store import StudyStore,StudyConflict
from traffic_api.study_trajectories import extract_speed_samples
from traffic_api.turning_api import NoStoreRoute


def create_study_speed_router(*,project_root,require_control):
    root=Path(project_root);store=StudyStore(root)
    router=APIRouter(prefix='/api/studies',tags=['offline speed observations'],route_class=NoStoreRoute)

    @router.post('/{study_id}/speed-observations',dependencies=[Depends(require_control)])
    async def import_observations(study_id:str,request:Request):
        body=await payload(request)
        if set(body)!={'expected_revision','trace_ref','calibration_id'}:
            raise HTTPException(422,'Expected revision, local trace reference and calibration ID are required')
        def execute():
            document=store.read(study_id)
            if type(body['expected_revision']) is not int or body['expected_revision']<1:raise ValueError('Expected revision must be a positive integer')
            if document['revision']!=body['expected_revision']:raise StudyConflict('Study revision changed; refresh before retry')
            calibrations=[row for row in document['calibrations'] if row['id']==body['calibration_id']]
            if len(calibrations)!=1:raise ValueError('Select an existing study calibration; none is invented')
            result=extract_speed_samples(root,body['trace_ref'],calibrations[0])
            existing={row['id']:row for row in document['speed_samples']};new=[]
            for sample in result['samples']:
                if sample['id'] in existing:
                    if canonical(sample)!=canonical(existing[sample['id']]):raise StudyConflict('Extracted passage conflicts with saved evidence')
                else:new.append(sample)
            if new:
                document['speed_samples'].extend(new);updated=store.update(study_id,document,body['expected_revision'])
            else:
                # Verify CAS even for a no-op after potentially lengthy file inspection.
                with store.locked():
                    updated=store.read(study_id)
                    if updated['revision']!=body['expected_revision']:raise StudyConflict('Study revision changed; refresh before retry')
            return {'study':updated,'imported_samples':len(new),'excluded':result['excluded'],'provenance':result['provenance']}
        try:return await run_in_threadpool(execute)
        except StudyConflict as error:raise HTTPException(409,str(error)) from None
        except FileNotFoundError:raise HTTPException(404,'Study or local worker trace not found') from None
        except (ValueError,TypeError,KeyError,OverflowError):raise HTTPException(422,'Trace, calibration or expected revision failed validation') from None
        except OSError:raise HTTPException(503,'Local study evidence storage is unavailable') from None
    return router
