"""Build an offline, blind labeling page for the verified local simulation clips."""
import argparse
import base64
from collections import defaultdict
import json
import math
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dataset_tools.validation import file_sha256
from training_tools.review import REVIEW_COLUMNS, select_views


def make_page(replay, clip, output, queue=None):
    import cv2
    session, requested, views = select_views(replay, clip, queue)
    if not views or requested != {v['source_track_id'] for v in views}:
        raise ValueError('The selected tracks must all have reviewable views')
    if output.suffix.lower() != '.html' or output.exists():
        raise ValueError('Choose a new HTML file')
    cv2.setNumThreads(1)
    groups = {}
    frames = defaultdict(list)
    for v in views:
        groups.setdefault(v['source_track_id'], []).append(v)
        frames[v['frame_index']].append(v)

    def encode(img):
        ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 91])
        if not ok:
            raise ValueError('JPEG encoding failed')
        return base64.b64encode(buf).decode('ascii')

    cap = cv2.VideoCapture(str(clip), cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, 1])
    try:
        for i in range(max(frames) + 1):
            if not cap.grab():
                raise ValueError('Incomplete source clip')
            if i not in frames:
                continue
            ok, img = cap.retrieve()
            for v in frames[i]:
                if not ok or img.shape[:2] != (v['height'], v['width']):
                    raise ValueError('Source dimensions changed')
                x, y = math.floor(v['left']), math.floor(v['top'])
                u, w = math.ceil(v['right']), math.ceil(v['bottom'])
                pad = max(4, round(max(u-x,w-y)*.1))
                v['jpeg'] = encode(img[max(0,y-pad):w+pad,max(0,x-pad):u+pad])
    finally:
        cap.release()
    if file_sha256(clip) != views[0]['source_sha256']:
        raise ValueError('Clip changed while preparing the review page')
    payload = dict(session=session, columns=REVIEW_COLUMNS, tracks=list(groups.values()))
    encoded = json.dumps(payload, allow_nan=False, separators=(',',':')).replace('<', r'\u003c')
    template = (ROOT/'training_tools/blind_review.html').read_text(encoding='utf-8')
    output.parent.mkdir(parents=True,exist_ok=True)
    with output.open('x', encoding='utf-8') as stream:
        stream.write(template.replace('__REPLAY_DATA__',encoded))
    print(f'{session}  {len(groups)} tracks, {len(views)} views, {output}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('clip','replay','output','queue'):
        parser.add_argument('--'+key,type=Path,required=key!='queue')
    args = parser.parse_args()
    make_page(args.replay,args.clip,args.output,args.queue)
