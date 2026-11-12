"""Finite local preparation CLI; recording, training and capture are never implicit."""
import argparse
import json
from pathlib import Path

from .contracts import canonical,new_study,validate_study
from .acceptance import evaluate_study
from .reporting import build_package


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-root',type=Path,default=Path(__file__).resolve().parents[1])
    commands=parser.add_subparsers(dest='command',required=True)
    create=commands.add_parser('new');create.add_argument('--name',required=True);create.add_argument('--site',required=True)
    create.add_argument('--timezone',default='Asia/Dubai');create.add_argument('--output',type=Path,required=True)
    readiness=commands.add_parser('readiness');readiness.add_argument('--request',default='config/validation/release-request.example.json')
    readiness.add_argument('--output',type=Path,required=True)
    for name in ('validate','evaluate','package'):
        command=commands.add_parser(name);command.add_argument('--input',type=Path,required=True)
        if name!='validate':command.add_argument('--output',type=Path,required=True)
    args=parser.parse_args(argv)
    if args.command=='readiness':
        from .readiness import inspect_pipeline
        with args.output.open('xb') as stream:stream.write(canonical(inspect_pipeline(args.project_root,args.request)))
        return 0
    if args.command=='new':
        with args.output.open('xb') as stream:stream.write(canonical(new_study(args.name,args.site,args.timezone)))
        return 0
    if args.input.stat().st_size>4*1024*1024:parser.error('Study input exceeds 4 MiB bound')
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError('Duplicate JSON key')
            result[key]=value
        return result
    study=validate_study(json.loads(args.input.read_text(encoding='utf-8'),object_pairs_hook=unique))
    if args.command=='validate':print(json.dumps({'state':'valid_draft','study_id':study['study_id']}));return 0
    # CLI intentionally has no database adapter. Real exports go through the API's scoped read-only PG snapshot.
    result=evaluate_study(study,args.project_root)
    if args.command=='evaluate':
        with args.output.open('xb') as stream:stream.write(canonical(result))
    else:build_package(study,result,args.output)
    return 0
