"""Import both published datasets without inventing gold mappings or test splits."""
import argparse
from pathlib import Path
from src.stage_two_datasets import import_citation_integrity, import_reference_errors, write_import


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--citation-integrity', type=Path, required=True)
    parser.add_argument('--reference-errors', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    for name, loader, path in (
        ('citation-integrity', import_citation_integrity, args.citation_integrity / 'Data/annotations.zip'),
        ('reference-errors', import_reference_errors, args.reference_errors / 'dataset/ReferenceErrorDetection_data.xlsx'),
    ):
        inputs, gold, audit = loader(path)
        write_import(args.output / name, inputs, gold, audit)
        print(name, len(inputs), 'formal_evaluation_ready=', audit['formal_evaluation_ready'])


if __name__ == '__main__':
    main()
