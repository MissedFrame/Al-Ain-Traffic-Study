"""CPU-only, metadata-only validation commands. Exit 2 means blocked readiness."""
import argparse
import json
import os
from pathlib import Path

from dataset_tools.paths import _absolute_path_without_reparse, _validate_relative_path
from .readiness import PROJECT_ROOT,inspect_readiness


class ValidationArgumentParser(argparse.ArgumentParser):
    def error(self,message):
        print(json.dumps({'state':'invalid','error_type':'ArgumentError',
            'error':'Invalid command arguments; use --help for usage.',
            'release_approved':False,'activated':False},sort_keys=True))
        raise SystemExit(1)


def write_report(report,path,*,project_root=PROJECT_ROOT):
    """Create an exclusive JSON report only inside this project's output/vision."""
    root=_absolute_path_without_reparse(Path(project_root))
    destination=Path(os.path.abspath(os.fspath(path)))
    allowed=root/'output/vision'
    try:relative=destination.relative_to(allowed).as_posix()
    except ValueError:raise ValueError('Reports must be under project output/vision') from None
    _validate_relative_path(relative)
    parent=root
    for part in destination.parent.relative_to(root).parts:
        parent=parent/part
        if not parent.exists():parent.mkdir()
        _absolute_path_without_reparse(parent)
    encoded=json.dumps(report,sort_keys=True,indent=2,allow_nan=False)+'\n'
    descriptor=os.open(destination,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_BINARY',0),0o600)
    with os.fdopen(descriptor,'w',encoding='utf-8',newline='\n') as output:
        output.write(encoded)
        output.flush();os.fsync(output.fileno())
    return destination.relative_to(root).as_posix()


def main(argv=None):
    parser=ValidationArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest='command',required=True)
    evaluate=sub.add_parser('evaluate',help='Score an explicit passage inventory and P4 assessment snapshot')
    evaluate.add_argument('--input',type=Path,required=True)
    readiness=sub.add_parser('readiness',help='Inspect local evidence; never authorize or activate a release')
    readiness.add_argument('--request',type=Path,required=True)
    for command in (evaluate,readiness):
        command.add_argument('--project-root',type=Path,default=PROJECT_ROOT)
        command.add_argument('--output',type=Path,help='New JSON file under project output/vision; never overwrite')
    args=parser.parse_args(argv)
    try:
        if args.command=='evaluate':
            from .evaluation import evaluate_file
            report=evaluate_file(args.input)
            code=0
        else:
            report=inspect_readiness(args.request,project_root=args.project_root)
            code=1 if report['state']=='invalid' else 2
        if args.output is None:
            print(json.dumps(report,sort_keys=True,allow_nan=False))
        else:
            relative=write_report(report,args.output,project_root=args.project_root)
            summary={'report':relative,'report_type':report['report_type'],'release_approved':False,
                     'activated':False,'state':report.get('state','evaluation_completed')}
            if args.command=='evaluate':
                summary.update(data_kind=report['data_kind'],data_kind_verified=False,
                    ground_truth_passages=report['input_accounting']['ground_truth_passages'],
                    end_to_end_coverage=report['end_to_end']['coverage'],
                    classifier_conditional_coverage=report['classifier_conditional']['coverage'])
            else:summary['blocked_gates']=list(report['gates'])
            print(json.dumps(summary,sort_keys=True,allow_nan=False))
        return code
    except (OSError,ValueError,TypeError,KeyError,RecursionError,OverflowError) as error:
        # Never echo an untrusted payload, private source path or credentials.
        print(json.dumps({'state':'invalid','error_type':type(error).__name__,
            'error':'Invalid input, unsafe path, changed evidence or unavailable exclusive output. See the input contract.',
            'release_approved':False,'activated':False},sort_keys=True))
        return 1


if __name__=='__main__':
    raise SystemExit(main())
