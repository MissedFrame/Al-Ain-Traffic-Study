"""Name the vehicle type of every counted crossing of a finished field run with the zero-shot classifier.

Run it in the crop-classifier environment on one run folder holding primary.json, frames.gz and final.json,
with the original video. The field run is only read. Keep the output private when --crops is used.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    from study_classification import field_zero_shot, zero_shot_policy

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--video', type=Path, required=True, help='Original video of the field run')
    parser.add_argument('--run', type=Path, required=True, help='Field run folder with primary.json, frames.gz and final.json')
    parser.add_argument('--output', type=Path, required=True, help='New JSON file for the crossings with their zero-shot class')
    parser.add_argument('--device', choices=('cuda', 'cpu'), default='cuda')
    parser.add_argument('--crops', type=Path, help='New folder that receives the scored crop of every view as a PNG')
    parser.add_argument('--trained-head', action='store_true',
                        help='Let the trained head name the class of every vehicle the zero-shot rule accepts')
    arguments = parser.parse_args()
    if arguments.output.exists() or (arguments.crops is not None and arguments.crops.exists()):
        parser.error('Choose a new output path and a new crops folder')
    document = field_zero_shot.classify_crossings(arguments.video, arguments.run, ROOT, device=arguments.device,
                                                  crops_directory=arguments.crops,
                                                  policy_id=zero_shot_policy.HEAD_POLICY_ID if arguments.trained_head
                                                  else zero_shot_policy.POLICY_ID)
    field_zero_shot.publish(arguments.output, document)
    print(json.dumps({'output': str(arguments.output), 'field_counts': document['field']['counts'],
                      'totals': document['totals'], 'processing': document['processing']}, indent=1))


if __name__ == '__main__':
    main()
