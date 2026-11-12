"""Read-only bridge to existing reviewed-dataset, annotation and CPU-release tools."""
from pathlib import Path
from dataset_tools.paths import safe_file
from validation_tools.readiness import inspect_readiness


def inspect_pipeline(project_root, request='config/validation/release-request.example.json'):
    root=Path(project_root)
    if request is None:
        return {'state':'blocked','reason':'readiness_request_not_supplied','training_performed':False}
    try:
        path=safe_file(root,request)
        result=inspect_readiness(path,project_root=root)
    except (OSError,ValueError,TypeError,KeyError) as error:
        return {'state':'invalid','reason':'readiness_inspection_failed','error_type':type(error).__name__,'training_performed':False}
    result['training_performed']=False
    result['workflow']=[
        {'stage':'dataset manifest / permission / grouped splits','command':'scripts/validate_training_manifest.py --help'},
        {'stage':'independent annotation review','command':'scripts/review_annotation_quality.py --help'},
        {'stage':'frozen dataset','command':'scripts/freeze_training_dataset.py --help'},
        {'stage':'CPU-only training after approved reviewed data','command':'scripts/train_cpu_classifier.py --help'},
        {'stage':'candidate / passage evaluation / release readiness','command':'scripts/validate_release.py --help'}]
    result['workflow_commands_are_instructions_only']=True
    return result
