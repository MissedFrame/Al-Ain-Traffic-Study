"""Pure NumPy/OpenCV parity with the training whole-vehicle recipe, no Torch."""
from __future__ import annotations


def validate_preprocessing(value):
    expected = {'input_size','margin','pad_value','frame_cache_bytes','version','color_input','color_model',
        'layout','dtype','value_scale','normalization_mean','normalization_std','resize','interpolation',
        'bbox_rounding','augmentation','center_crop'}
    if not isinstance(value,dict) or set(value) != expected:
        raise ValueError('Preprocessing metadata does not match the P3 whole-vehicle recipe')
    fixed = {'version':1,'color_input':'BGR','color_model':'RGB','layout':'CHW','dtype':'float32',
        'value_scale':'divide_by_255','normalization_mean':[0,0,0],'normalization_std':[1,1,1],
        'resize':'aspect_preserving_centered_letterbox','interpolation':'opencv_INTER_LINEAR',
        'bbox_rounding':'floor_min_ceil_max_after_margin_and_clip','augmentation':'none','center_crop':False}
    if any(value[key] != wanted for key,wanted in fixed.items()):
        raise ValueError('Preprocessing color/normalization/geometry contract differs from training')
    if type(value['input_size']) is not int or not 64 <= value['input_size'] <= 512 or value['input_size'] % 32:
        raise ValueError('Unsupported classifier input size')
    if type(value['margin']) not in {int,float} or not 0 <= value['margin'] <= .25 or type(value['pad_value']) is not int or not 0 <= value['pad_value'] <= 255:
        raise ValueError('Invalid margin/padding')
    if type(value['frame_cache_bytes']) is not int or not 0 <= value['frame_cache_bytes'] <= 256*1024*1024:
        raise ValueError('Invalid training cache metadata')
    return value
