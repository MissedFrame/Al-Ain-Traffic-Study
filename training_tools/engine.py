"""Bounded offline CPU FP32 classifier training with group-level validation."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
import json
import math
import os
from pathlib import Path
import time

from .metrics import CLASS_ORDER, group_metrics
from .models import CANDIDATES, configure_cpu, create_model, save_checkpoint


@dataclass(frozen=True)
class TrainingSettings:
    candidate: str = 'mobilenet_v3_small'
    epochs: int = 5
    batch_size: int = 8
    threads: int = 4
    seed: int = 42
    learning_rate: float = 0.001
    patience: int = 2
    input_size: int = 224
    confidence_threshold: float = 0.0
    max_groups: int = 20_000
    max_steps: int = 1000
    channels_last: bool = False

    def validate(self):
        for name, low, high in (('epochs', 1, 100), ('batch_size', 1, 64),
                ('threads', 1, 16), ('seed', 0, 2**31 - 1), ('patience', 1, 100),
                ('input_size', 64, 512), ('max_groups', 1, 100_000), ('max_steps', 1, 100_000)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f'{name} must be an integer in [{low}, {high}]')
        if self.candidate not in CANDIDATES or self.input_size % 32:
            raise ValueError('Unsupported architecture or input size not divisible by 32')
        if self.batch_size * self.input_size**2 > 4 * 1024 * 1024:
            raise ValueError('Batch/input pixel budget exceeds the bounded CPU pilot limit')
        for name, low, high in (('learning_rate', 1e-7, 0.1), ('confidence_threshold', 0.0, 1.0)):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
                raise ValueError(f'{name} must be finite and in [{low}, {high}]')
        if not isinstance(self.channels_last, bool):
            raise ValueError('channels_last must be boolean')
        return self


def _write_json(path, value):
    with Path(path).open('x', encoding='utf-8') as output:
        json.dump(value, output, sort_keys=True, indent=2, allow_nan=False)
        output.write('\n')
        output.flush()
        os.fsync(output.fileno())


def _check_batch(images, labels, groups, settings, torch):
    if (not isinstance(images, torch.Tensor) or images.device.type != 'cpu'
            or images.dtype != torch.float32 or images.ndim != 4
            or tuple(images.shape[1:]) != (3, settings.input_size, settings.input_size)
            or not torch.isfinite(images).all().item()):
        raise ValueError('Expected finite CPU FP32 NCHW input with configured dimensions')
    if (not isinstance(labels, torch.Tensor) or labels.device.type != 'cpu'
            or labels.dtype != torch.int64 or labels.shape != (images.shape[0],)
            or (labels < 0).any().item() or (labels >= 4).any().item()):
        raise ValueError('Expected CPU integer labels in fixed four-way class order')
    if len(groups) != images.shape[0] or any(not isinstance(group, str) or not group.strip() or len(group) > 128 for group in groups):
        raise ValueError('Expected bounded physical-group identifiers')
    return images.contiguous(memory_format=torch.channels_last) if settings.channels_last else images


def _loader(dataset, settings, *, shuffle, torch):
    generator = torch.Generator(device='cpu').manual_seed(settings.seed)
    return torch.utils.data.DataLoader(dataset, batch_size=settings.batch_size,
        shuffle=shuffle, num_workers=0, pin_memory=False, drop_last=False,
        generator=generator)


def evaluate_model(model, dataset, settings, *, majority_class_index=None):
    """Evaluate every supplied validation view and aggregate by physical group."""
    import torch
    model.eval()
    probabilities, labels_all, groups_all = [], [], []
    started = time.perf_counter()
    with torch.inference_mode():
        for images, labels, groups in _loader(dataset, settings, shuffle=False, torch=torch):
            images = _check_batch(images, labels, groups, settings, torch)
            logits = model(images)
            if logits.shape != (len(groups), 4) or not torch.isfinite(logits).all().item():
                raise ValueError('Model returned invalid validation logits')
            probabilities.extend(torch.softmax(logits, dim=1).tolist())
            labels_all.extend(labels.tolist())
            groups_all.extend(groups)
    metadata = getattr(dataset, 'group_metadata', None)
    report = group_metrics(probabilities, labels_all, groups_all,
        settings.confidence_threshold, majority_class_index=majority_class_index,
        group_metadata=metadata)
    return {'metrics': report, 'probabilities': probabilities, 'labels': labels_all,
            'groups': groups_all, 'seconds': time.perf_counter() - started}


def _peak_memory():
    """Process high-water working set when available, including imports."""
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD),
                *[(name, ctypes.c_size_t) for name in ('PeakWorkingSetSize', 'WorkingSetSize',
                    'QuotaPeakPagedPoolUsage', 'QuotaPagedPoolUsage', 'QuotaPeakNonPagedPoolUsage',
                    'QuotaNonPagedPoolUsage', 'PagefileUsage', 'PeakPagefileUsage')]]
        counters = Counters(); counters.cb = ctypes.sizeof(counters)
        handle = ctypes.windll.kernel32.GetCurrentProcess
        handle.restype = wintypes.HANDLE
        query = ctypes.windll.psapi.GetProcessMemoryInfo
        query.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        query.restype = wintypes.BOOL
        if query(handle(), ctypes.byref(counters), counters.cb):
            return int(counters.PeakWorkingSetSize)
    else:
        import resource
        import sys
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(value if sys.platform == 'darwin' else value * 1024)
    return None


def train_model(train_dataset, validation_dataset, settings, output_dir, provenance,
                *, calibration_dataset=None, max_accepted_error=None):
    """Train scratch candidates explicitly offline; never load the final test.

    The caller owns source-rights/frozen-dataset gates and an exclusive run
    directory. Output is exploratory and cannot activate a production model.
    """
    if not isinstance(settings, TrainingSettings):
        raise ValueError('settings must be a TrainingSettings instance')
    settings.validate()
    if type(len(train_dataset)) is not int or not 1 <= len(train_dataset) <= settings.max_groups:
        raise ValueError('Training dataset must contain a bounded positive group count')
    if type(len(validation_dataset)) is not int or not 1 <= len(validation_dataset) <= settings.max_groups * 3:
        raise ValueError('Validation view count is empty or exceeds the bounded group/view policy')
    if not isinstance(provenance, dict):
        raise ValueError('Run provenance must be a JSON object')
    output_dir = Path(output_dir)
    if not output_dir.is_dir() or output_dir.is_symlink():
        raise ValueError('Caller must create a local exclusive run directory')
    names = ('model.pt', 'metrics.json', 'calibration.json', 'history.json')
    if any(os.path.lexists(output_dir / name) for name in names):
        raise ValueError('Training artifacts already exist; never overwrite a run')
    declared_train_groups = getattr(train_dataset, 'group_ids', None)
    declared_validation_groups = getattr(validation_dataset, 'group_ids', None)
    if declared_train_groups is not None and declared_validation_groups is not None:
        if set(declared_train_groups) & set(declared_validation_groups):
            raise ValueError('A declared physical group is shared by training and validation')
    if (calibration_dataset is None) != (max_accepted_error is None):
        raise ValueError('Calibration requires a reserved dataset and an explicit error budget')
    if calibration_dataset is not None:
        if not 1 <= len(calibration_dataset) <= settings.max_groups * 3:
            raise ValueError('Calibration view count is outside the configured budget')
        if set(calibration_dataset.group_ids) & (set(train_dataset.group_ids) | set(validation_dataset.group_ids)):
            raise ValueError('Calibration groups must be held out from both learning and selection')
    declared_labels = getattr(train_dataset, 'group_labels', None)
    frozen_majority = None
    if declared_labels is not None:
        if not isinstance(declared_labels, dict) or not declared_labels:
            raise ValueError('Training group-label metadata must be a nonempty mapping')
        if declared_train_groups is not None and set(declared_labels) != set(declared_train_groups):
            raise ValueError('Training group labels and declared group IDs differ')
        if any(type(label) is not int or not 0 <= label < 4 for label in declared_labels.values()):
            raise ValueError('Declared training group labels must use fixed class indices')
        frozen_counts = Counter(declared_labels.values())
        frozen_majority = max(range(4), key=lambda index: frozen_counts[index])
    runtime = configure_cpu(settings.threads, settings.seed)
    import torch
    started = time.perf_counter()
    model = create_model(settings.candidate)
    if settings.channels_last:
        model = model.to(memory_format=torch.channels_last)
    optimizer = torch.optim.AdamW(model.parameters(), lr=settings.learning_rate, weight_decay=1e-4)
    loss_fn = torch.nn.CrossEntropyLoss()
    history = []; best_score = None; best_state = None; best_validation = None
    best_epoch = 0; stale_epochs = 0; steps_total = 0
    training_groups = None
    stop_reason = 'epoch_budget_completed'
    train_loader = _loader(train_dataset, settings, shuffle=True, torch=torch)
    for epoch in range(settings.epochs):
        if hasattr(train_dataset, 'set_epoch'):
            train_dataset.set_epoch(epoch)
        model.train()
        epoch_started = time.perf_counter()
        total_loss = 0.0; samples = 0; epoch_steps = 0
        seen = set(); class_counts = Counter()
        for images, labels, groups in train_loader:
            images = _check_batch(images, labels, groups, settings, torch)
            for group, label in zip(groups, labels.tolist(), strict=True):
                if group in seen:
                    raise ValueError('Training must sample one crop per physical group per epoch')
                seen.add(group); class_counts[label] += 1
            optimizer.zero_grad(set_to_none=True)
            logits = model(images)
            if logits.shape != (len(groups), 4) or not torch.isfinite(logits).all().item():
                raise ValueError('Model returned invalid training logits')
            loss = loss_fn(logits, labels)
            if not torch.isfinite(loss).item():
                raise ValueError('Training loss is non-finite')
            loss.backward()
            for parameter in model.parameters():
                if parameter.grad is not None and not torch.isfinite(parameter.grad).all().item():
                    raise ValueError('Training gradient is non-finite')
            optimizer.step()
            total_loss += float(loss.detach()) * len(groups)
            samples += len(groups); epoch_steps += 1; steps_total += 1
            if steps_total >= settings.max_steps:
                stop_reason = 'optimizer_step_budget_reached'
                break
        if training_groups is not None and stop_reason != 'optimizer_step_budget_reached' and seen != training_groups:
            raise ValueError('Training physical groups changed between complete epochs')
        if training_groups is None:
            training_groups = seen
        majority = frozen_majority if frozen_majority is not None else max(range(4), key=lambda index: class_counts[index])
        train_seconds = time.perf_counter() - epoch_started
        validation = evaluate_model(model, validation_dataset, settings, majority_class_index=majority)
        if set(validation['groups']) & training_groups:
            raise ValueError('A physical group is shared by training and validation')
        metrics = validation['metrics']
        if frozen_majority is None and metrics['majority_class_baseline'] is not None:
            metrics['majority_class_baseline']['source'] = 'sampled_training_groups_this_epoch'
        score = (metrics['macro_f1'], -metrics['group_negative_log_likelihood'])
        improved = best_score is None or score > best_score
        if improved:
            best_score = score
            best_state = {name: tensor.detach().cpu().clone() for name, tensor in model.state_dict().items()}
            best_validation = validation
            best_epoch = epoch + 1
            stale_epochs = 0
        else:
            stale_epochs += 1
        history.append({'epoch': epoch + 1, 'sampled_training_groups': samples,
            'class_group_counts': {CLASS_ORDER[index]: class_counts[index] for index in range(4)},
            'optimizer_steps': epoch_steps, 'training_group_cross_entropy': total_loss / samples,
            'training_seconds': train_seconds, 'seconds_per_optimizer_step': train_seconds / epoch_steps,
            'validation_seconds': validation['seconds'], 'validation_macro_f1': metrics['macro_f1'],
            'validation_group_negative_log_likelihood': metrics['group_negative_log_likelihood'],
            'validation_closed_set_accuracy': metrics['closed_set_accuracy'], 'best_so_far': improved})
        if stop_reason == 'optimizer_step_budget_reached':
            break
        if stale_epochs >= settings.patience:
            stop_reason = 'validation_early_stopping'
            break
    if best_state is None or best_validation is None:
        raise ValueError('No finite validation checkpoint was produced')
    model.load_state_dict(best_state, strict=True)
    model.eval()
    checkpoint_hash = save_checkpoint(model, output_dir / 'model.pt',
        candidate=settings.candidate, input_size=settings.input_size)
    calibration = {'method': 'none_exploratory_closed_set', 'fit_split': 'validation',
        'threshold': settings.confidence_threshold, 'accept_none': False,
        'class_order': list(CLASS_ORDER), 'unknown_class_recognition_validated': False,
        'project_acceptance_evaluated': False, 'selected_for_release': False,
        'note': 'No project rejection target or temperature calibration has been approved.'}
    if calibration_dataset is not None:
        from .calibration import fit_calibration
        held = evaluate_model(model, calibration_dataset, settings)
        calibration = fit_calibration(held['probabilities'], held['labels'], held['groups'], max_accepted_error)
    _write_json(output_dir / 'metrics.json', best_validation['metrics'])
    _write_json(output_dir / 'calibration.json', calibration)
    _write_json(output_dir / 'history.json', history)
    return {'schema_version': 1, 'valid': True, 'operation': 'train_scratch_cpu',
        'candidate': settings.candidate, 'class_order': list(CLASS_ORDER),
        'checkpoint': 'model.pt', 'checkpoint_sha256': checkpoint_hash,
        'settings': asdict(settings), 'runtime': runtime, 'epochs_completed': len(history),
        'optimizer_steps': steps_total, 'stop_reason': stop_reason, 'best_epoch': best_epoch,
        'selection_rule': 'validation_group_macro_f1_then_lower_group_negative_log_likelihood',
        'validation_metrics': best_validation['metrics'], 'calibration': calibration,
        'history': history, 'elapsed_seconds': time.perf_counter() - started,
        'peak_process_working_set_bytes': _peak_memory(),
        'memory_scope': 'process_high_water_including_imports_not_training_allocation_delta',
        'pretrained_weights': None, 'provenance': provenance,
        'final_test_opened': False, 'selected_for_release': False,
        'project_acceptance_evaluated': False}
