"""Make a self-contained Ultralytics export reproducible without changing its graph."""
import onnx


def stable_bytes(model):
    # Ultralytics writes the current timestamp even for identical inputs.
    # Retain class names, preprocessing, precision and every other property.
    onnx.checker.check_model(model)
    for index in reversed(range(len(model.metadata_props))):
        if model.metadata_props[index].key == 'date':
            del model.metadata_props[index]
    return model.SerializeToString(deterministic=True)
