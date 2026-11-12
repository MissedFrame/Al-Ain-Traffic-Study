"""Extract confirmed source-timed offline passages; never edits a saved study."""
import sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'backend/src')]
import argparse,json
from traffic_api.study_trajectories import extract_speed_samples
from study_tools.contracts import canonical,MAX_BYTES,validate_study


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-root',type=Path,default=ROOT)
    parser.add_argument('--study',type=Path,required=True)
    parser.add_argument('--trace-ref',required=True)
    parser.add_argument('--calibration-id',required=True)
    parser.add_argument('--output',type=Path)
    args=parser.parse_args(argv)
    if args.study.stat().st_size>MAX_BYTES:parser.error('Study metadata exceeds bound')
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError('Duplicate study JSON field')
            result[key]=value
        return result
    study=validate_study(json.loads(args.study.read_text('utf-8'),object_pairs_hook=unique,
        parse_constant=lambda _:(_ for _ in ()).throw(ValueError('Nonfinite study JSON'))))
    calibrations=[row for row in study['calibrations'] if row['id']==args.calibration_id]
    if len(calibrations)!=1:parser.error('Select one existing study calibration')
    result=extract_speed_samples(args.project_root,args.trace_ref,calibrations[0])
    if args.output:
        with args.output.open('xb') as stream:stream.write(canonical(result))
    else:print(canonical({'provenance':result['provenance'],'excluded':result['excluded']}).decode('utf-8'))
    return 0

if __name__=='__main__':raise SystemExit(main())
