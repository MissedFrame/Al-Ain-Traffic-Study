"""Stream a retained JSONL trace into bounded offline evidence diagnostics."""
import argparse,hashlib,json
from pathlib import Path
from traffic_api.quality_diagnostics import QualityDiagnostics

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--observations',type=Path,required=True);p.add_argument('--configuration',type=Path)
    p.add_argument('--output',type=Path,required=True);p.add_argument('--max-samples',type=int,default=128)
    args=p.parse_args()
    if args.output.exists():raise ValueError('Refusing to overwrite existing diagnostic evidence')
    cfg=None
    if args.configuration:
        raw=json.loads(args.configuration.read_text(encoding='utf-8'))
        cfg=raw.get('turning_configuration',raw).get('config',raw)
    observer=QualityDiagnostics(cfg,max_samples=args.max_samples)
    digest=hashlib.sha256();number=0
    with args.observations.open('rb') as stream:
        while True:
            line=stream.readline(2*1024*1024+1)
            if not line:break
            number+=1
            if len(line)>2*1024*1024:raise ValueError(f'Observation line{number} exceeds bounded protocol size')
            digest.update(line)
            frame=json.loads(line)
            if frame.get('type','frame')=='frame':observer.observe(frame)
    result=observer.finish()
    result['observations_sha256']=digest.hexdigest()
    args.output.parent.mkdir(parents=True,exist_ok=True)
    args.output.write_text(json.dumps(result,indent=2)+'\n',encoding='utf-8')
    print(json.dumps({'output':str(args.output),'counters':result['counters']}))

if __name__=='__main__':main()
