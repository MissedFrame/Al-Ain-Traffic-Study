"""Build the blind labelling page for one labeller of a benchmark dataset."""
import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from classifier_benchmark import contract, labelling
from dataset_tools.capture_classes import DEFAULT_CAPTURE_TAXONOMY, load_capture_taxonomy


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset', type=Path, required=True, help='dataset directory holding manifest.json and crops/')
    parser.add_argument('--labeller', required=True, help='identifier of the person labelling; names the exported CSV')
    parser.add_argument('--taxonomy', type=Path, default=DEFAULT_CAPTURE_TAXONOMY, help='capture class taxonomy to label with')
    arguments = parser.parse_args()
    taxonomy = load_capture_taxonomy(arguments.taxonomy)
    page = labelling.build_page(arguments.dataset, arguments.labeller, taxonomy)
    manifest = contract.load_manifest(arguments.dataset)
    view_count = sum(len(track['views']) for track in manifest['tracks'])
    print(f'{manifest["dataset_id"]}  {len(manifest["tracks"])} tracks, {view_count} views, {len(taxonomy["classes"])} classes')
    print(f'Open in Chrome or Firefox: {page.resolve()}')
    print(f'Save the exported sheet as: {(arguments.dataset / contract.LABELS_DIRECTORY / f"{arguments.labeller}.csv").resolve()}')


if __name__ == '__main__':
    main()
