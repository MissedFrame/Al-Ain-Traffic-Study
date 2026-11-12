"""Read-only composite classifier preflight; never selects a model or starts video."""
from pathlib import Path
import argparse
import json
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from study_classification.bundle import load_bundle

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest',type=Path,required=True)
    parser.add_argument('--offline-shadow',action='store_true')
    args=parser.parse_args()
    try:
        bundle=load_bundle(args.manifest,allow_shadow=args.offline_shadow)
        result={'valid':True,'bundle_id':bundle.bundle_id,'manifest_sha256':bundle.sha256,
            'release_ready':bundle.release_ready,'reasons':list(bundle.readiness_reasons),
            'activated':False,'camera_started':False}
    except (OSError,ValueError,TypeError,KeyError,RecursionError,OverflowError) as error:
        result={'valid':False,'release_ready':False,'activated':False,'camera_started':False,'error':str(error)}
    print(json.dumps(result,sort_keys=True,allow_nan=False))
    return 0 if result['valid'] else 1

if __name__=='__main__':raise SystemExit(main())
