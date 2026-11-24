"""Prepare ordered task IDs and attest the actual HF cache revision; no LLM."""
from dataclasses import asdict
import argparse
import json
from pathlib import Path
import re

from pi_agent_py.application.evaluation.tasks import CodingTask

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[3]
DATASET='SWE-bench/SWE-bench_Lite'


def select_rows(dataset,ids,revision):
    if not re.fullmatch(r'[0-9a-f]{40}',revision):
        raise ValueError('revision must be a full HF commit hash')
    cache_files=getattr(dataset,'cache_files',())
    if not cache_files or any(revision not in Path(row['filename']).parts for row in cache_files):
        raise ValueError('actual cached dataset revision differs or cannot be verified; do not relabel a fallback cache')
    if not isinstance(ids,list) or not ids or any(not isinstance(i,str) for i in ids) or len(set(ids))!=len(ids):
        raise ValueError('select unique instance IDs')
    rows={row['instance_id']:dict(row) for row in dataset if row['instance_id'] in ids}
    if set(rows)!=set(ids):
        raise ValueError('instance IDs not found in the pinned split')
    return [rows[i] for i in ids]


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision',required=True)
    parser.add_argument('--split',choices=('dev','test'),default='test')
    parser.add_argument('--instances',type=Path,default=HERE/'instances.json')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    if not re.fullmatch(r'[0-9a-f]{40}',args.revision):
        raise ValueError('revision must be a full HF commit hash before downloading')
    output=args.output.resolve()
    output.relative_to((ROOT/'.tmp').resolve())
    if output.exists():
        raise ValueError('output already exists; keep prepared data immutable')
    from datasets import load_dataset
    dataset=load_dataset(DATASET,revision=args.revision,split=args.split,
                         cache_dir=str(ROOT/'.tmp/evaluation/cache/huggingface/datasets'))
    ids=json.loads(args.instances.read_text(encoding='utf-8'))
    rows=select_rows(dataset,ids,args.revision)
    source={'dataset':DATASET,'revision':args.revision,'split':args.split,'cache_revision_verified':'true'}
    output.mkdir(parents=True)
    (output/'tasks.json').write_text(json.dumps({'source':source,'tasks':[asdict(CodingTask.from_row(row)) for row in rows]},indent=2),encoding='utf-8')
    (output/'grader-data.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
    (output/'dataset-evidence.json').write_text(json.dumps({'requested_revision':args.revision,
        'actual_cache_revision_verified':True,'cache_files':dataset.cache_files},indent=2),encoding='utf-8')
    print(json.dumps({'selected_instances':len(rows),'actual_cache_revision_verified':True,'paid_model_calls':0}))
