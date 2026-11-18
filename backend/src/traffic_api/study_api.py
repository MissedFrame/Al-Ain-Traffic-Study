"""Local-only study workbench; draft metadata never writes traffic history."""
from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from dataset_tools.paths import safe_file, _absolute_path_without_reparse
from study_tools.contracts import MAX_BYTES, canonical, validate_study
from study_tools.acceptance import evaluate_study
from study_tools.reporting import build_package
from study_tools.spool import SnapshotIntegrityError
from traffic_api.study_store import StudyConflict, StudyStore
from traffic_api.study_recording import compute_recording, operational_preflight, record_local_file, digest_file
from traffic_api.study_speed import compute_speed
from traffic_api.study_live_speed import compute_postgresql_speed
from traffic_api.study_snapshot import snapshot_events
from traffic_api.study_package_jobs import PackageJobs
from traffic_api.turning_api import NoStoreRoute


async def payload(request):
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > MAX_BYTES:
            raise HTTPException(413, 'Study metadata exceeds 4 MiB limit')
    def unique(pairs):
        result = {}
        for key,value in pairs:
            if key in result:
                raise ValueError('Duplicate JSON field')
            result[key] = value
        return result
    try:
        value = json.loads(chunks, object_pairs_hook=unique,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite JSON')))
        if type(value) is not dict:
            raise ValueError('JSON object required')
        return value
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise HTTPException(422, 'A bounded finite JSON object with unique fields is required') from None


def create_study_router(*, project_root, require_control, session_factory=None, allowed_origins=None,
                        prototype_run_resolver=None, prototype_only=False):
    root = _absolute_path_without_reparse(Path(project_root))
    store = StudyStore(root)
    origins = frozenset(allowed_origins if allowed_origins is not None else (
        'http://localhost:5173','http://127.0.0.1:5173',
        'http://localhost:8000','http://127.0.0.1:8000'))
    router = APIRouter(prefix='/api/studies', tags=['study workbench'],route_class=NoStoreRoute)

    def local_read(request: Request):
        if not request.client or request.client.host not in {'127.0.0.1','::1'}:
            raise HTTPException(403, 'Study workbench is local to this PC')
        origin = request.headers.get('origin')
        if origin and origin not in origins:
            raise HTTPException(403, 'Origin not allowed for study workbench')

    async def execute(function, *args, **kwargs):
        try:
            return await run_in_threadpool(function,*args,**kwargs)
        except StudyConflict as error:
            raise HTTPException(409,str(error)) from None
        except SnapshotIntegrityError as error:
            raise HTTPException(409,str(error)) from None
        except FileNotFoundError:
            raise HTTPException(404,'Study or generated artifact not found') from None
        except (ValueError, KeyError, TypeError, OverflowError) as error:
            # Validators use local field descriptions; do not leak OS errors/paths.
            message = str(error) if isinstance(error,ValueError) else 'Study field validation failed'
            raise HTTPException(422,message) from None
        except OSError:
            raise HTTPException(503,'Local study storage is unavailable; refresh before retry') from None

    def evaluate(document):
        if document.get('schema_version')==3:
            if prototype_run_resolver is None:raise SnapshotIntegrityError('Prototype run resolver is unavailable')
            profile=document['prototype_profile']
            run=prototype_run_resolver(profile['run_id'],profile['run_manifest_sha256'])
            snapshot=snapshot_events(document,session_factory,project_root=root,prototype_run=run)
            return evaluate_study(document,root,derived={'snapshot':snapshot})
        recording = compute_recording(document,root)
        speed = compute_speed(document,root)
        snapshot = snapshot_events(document,session_factory,project_root=root)
        speed['postgresql'] = compute_postgresql_speed(document,snapshot,root)
        evaluation = evaluate_study(document,root,derived={'recording':recording,
            'speed':speed,'snapshot':snapshot})
        evaluation['preflight'] = operational_preflight(root,document,recording)
        evaluation['preflight']['recovery_exercise'] = store.recovery_status(document['study_id'])
        return evaluation

    def generate_package(document,package_id=None):
        if document.get('schema_version')==3 and document['prototype_profile']['expected_review_selection_sha256'] is None:
            raise SnapshotIntegrityError('Preview and save a review selection before generating a package')
        evaluation=evaluate(document)
        study_id=document['study_id'];parent=store.directory(study_id)/'packages'
        parent.mkdir(exist_ok=True);_absolute_path_without_reparse(parent)
        package_id=package_id or str(uuid4())
        manifest=build_package(document,evaluation,parent/package_id,project_root=root)
        return {**manifest,'package_id':package_id,
            'downloads':[{**file,'url':f'/api/studies/{study_id}/files/{package_id}/{file["name"]}'}
                for file in manifest['files']]+[{'name':'manifest.json',
                'url':f'/api/studies/{study_id}/files/{package_id}/manifest.json'}]}

    jobs=PackageJobs(store,generate_package)
    # The application owner registers this manager's close() at shutdown.
    router.study_package_jobs=jobs

    def require_profile(document):
        if prototype_only and document.get('schema_version')!=3:
            raise HTTPException(404,'Prototype study not found')
        return document

    def read_document(study_id):
        return require_profile(store.read(study_id))

    @router.get('',dependencies=[Depends(local_read)])
    async def list_studies():
        documents=await execute(store.list)
        return {'items':[row for row in documents if row.get('schema_version')==3] if prototype_only else documents}

    @router.post('',dependencies=[Depends(require_control)])
    async def create(request: Request):
        body = await payload(request)
        require_profile(body)
        return {'study':await execute(store.create,body)}

    @router.get('/{study_id}',dependencies=[Depends(local_read)])
    async def read(study_id: str):
        return {'study':await execute(read_document,study_id)}

    @router.put('/{study_id}',dependencies=[Depends(require_control)])
    async def update(study_id: str,request: Request):
        body = await payload(request)
        if set(body) != {'expected_revision','study'}:
            raise HTTPException(422,'Expected revision and study are required')
        if prototype_only:
            await execute(read_document,study_id)
            if type(body['study']) is not dict:raise HTTPException(422,'Prototype study object required')
            require_profile(body['study'])
        return {'study':await execute(store.update,study_id,body['study'],body['expected_revision'])}

    @router.post('/{study_id}/evaluate',dependencies=[Depends(require_control)])
    async def evaluation(study_id: str,request: Request):
        if await payload(request) != {}:
            raise HTTPException(422,'Evaluation requires an empty object')
        document = await execute(read_document,study_id)
        return {'evaluation':await execute(evaluate,document)}

    @router.post('/{study_id}/package',dependencies=[Depends(require_control)])
    async def package(study_id: str,request: Request):
        if await payload(request) != {}:
            raise HTTPException(422,'Package creation requires an empty object')
        document = await execute(store.read,study_id)
        def generate():
            with jobs.synchronous():return generate_package(document)
        return {'manifest':await execute(generate)}

    @router.post('/{study_id}/package-jobs',dependencies=[Depends(require_control)])
    async def start_package_job(study_id: str,request: Request):
        body=await payload(request)
        if set(body)!={'expected_revision','job_id'}:raise HTTPException(422,'Package job requires expected_revision and a client UUID job_id')
        if prototype_only:await execute(read_document,study_id)
        return {'job':await execute(jobs.submit,study_id,body['job_id'],body['expected_revision'])}

    @router.get('/{study_id}/package-jobs/{job_id}',dependencies=[Depends(local_read)])
    async def read_package_job(study_id: str,job_id: str):
        if prototype_only:await execute(read_document,study_id)
        return {'job':await execute(jobs.get,study_id,job_id)}

    @router.post('/{study_id}/recording',dependencies=[Depends(require_control)])
    async def recording(study_id: str,request: Request):
        body = await payload(request)
        if set(body) != {'expected_revision','source','started_at','duration_seconds'}:
            raise HTTPException(422,'Recording requires expected revision, local source, source origin and finite duration')
        document = await execute(store.read,study_id)
        if type(body['expected_revision']) is not int or document['revision'] != body['expected_revision']:
            raise HTTPException(409,'Study revision changed; refresh before retry')
        source = body['source']
        allowed = {'output/vision/youtube-goeU8KsBkcE/sample.mp4','output/vision/youtube-7LrWGGJFEJo/sample.mp4'}
        if type(source) is not str or (source not in allowed and not source.startswith('data/footage/')):
            raise HTTPException(422,'Select a testing source or a local data/footage file')
        if Path(source).suffix.lower() not in {'.mp4','.mov','.mkv','.avi','.webm'}:
            raise HTTPException(422,'A supported local video file is required')
        def retain():
            segment = record_local_file(root,source,body['started_at'],body['duration_seconds'],study_id=study_id)
            document['recording_segments'].append(segment)
            # A concurrent draft update is intentionally not overwritten. The
            # immutable segment remains on disk for reconciliation after a 409.
            updated = store.update(study_id,document,body['expected_revision'])
            return {'study':updated,'segment':segment}
        return await execute(retain)

    @router.post('/{study_id}/recovery',dependencies=[Depends(require_control)])
    async def recovery(study_id: str,request: Request):
        if await payload(request) != {}:
            raise HTTPException(422,'Recovery rehearsal requires an empty object')
        return {'recovery':await execute(store.rehearse_recovery,study_id)}

    @router.post('/{study_id}/recording-manifest',dependencies=[Depends(require_control)])
    async def import_recording(study_id: str,request: Request):
        body = await payload(request)
        if set(body) != {'expected_revision','manifest_ref'}:
            raise HTTPException(422,'Expected revision and a local recorder state manifest are required')
        document = await execute(store.read,study_id)
        if type(body['expected_revision']) is not int or body['expected_revision'] != document['revision']:
            raise HTTPException(409,'Study revision changed; refresh before retry')
        def merge():
            from traffic_api.study_recorder import read_manifest_segments
            state = read_manifest_segments(root,body['manifest_ref'])
            segments = state['recording_segments']
            if type(segments) is not list or not segments or len(segments)>10000:
                raise ValueError('Recorder state requires 1..10000 retained segments')
            probe_document = validate_study({**document,'recording_segments':segments})
            verified = compute_recording(probe_document,root)
            if verified['invalid_segments'] or len(verified['segments']) != len(segments):
                raise ValueError('Recorder segment evidence failed independent local re-probe/hash validation')
            by_id = {row['id']:row for row in document['recording_segments']}
            by_path = {row['path']:row for row in document['recording_segments']}
            imported = []
            for segment in segments:
                if segment['id'] in by_id:
                    if canonical(by_id[segment['id']]) != canonical(segment):
                        raise StudyConflict('Recorder segment identity conflicts with saved study evidence')
                    continue
                if segment['path'] in by_path:
                    raise StudyConflict('A retained path already belongs to another segment identity')
                by_id[segment['id']] = segment;by_path[segment['path']] = segment
                imported.append(segment)
            document['recording_segments'].extend(imported)
            if imported:
                updated = store.update(study_id,document,body['expected_revision'])
            else:
                updated = store.read(study_id)
                if updated['revision'] != body['expected_revision']:
                    raise StudyConflict('Study revision changed; refresh before retry')
            return {'study':updated,'imported_segments':len(imported),'manifest_ref':body['manifest_ref']}
        return await execute(merge)

    @router.get('/{study_id}/files/{package_id}/{filename}',dependencies=[Depends(local_read)])
    async def download(study_id: str,package_id: str,filename: str):
        def authorized():
            if prototype_only:read_document(study_id)
            store.identity(package_id)
            directory = store.directory(study_id)/'packages'/package_id
            _absolute_path_without_reparse(directory)
            manifest_path = safe_file(directory,'manifest.json')
            if manifest_path.stat().st_size > MAX_BYTES:
                raise ValueError('Generated manifest exceeds metadata limit')
            manifest = json.loads(manifest_path.read_text('utf-8'))
            allowed = {row['name']:row for row in manifest['files']}
            if filename != 'manifest.json' and filename not in allowed:
                raise FileNotFoundError()
            path = safe_file(directory,filename)
            if filename in allowed and (path.stat().st_size != allowed[filename]['bytes']
                    or digest_file(path) != allowed[filename]['sha256']):
                raise StudyConflict('Generated artifact integrity check failed')
            return path
        path = await execute(authorized)
        return FileResponse(path,filename=filename,headers={'Cache-Control':'no-store'})

    if prototype_only:
        safe={'list_studies','create','read','update','evaluation','start_package_job','read_package_job','download'}
        router.routes[:]=[route for route in router.routes if getattr(route.endpoint,'__name__','') in safe]
    return router
