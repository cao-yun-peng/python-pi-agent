"""Summarize saved gold-test evidence, without changing grading outcomes."""
import json
from pathlib import Path
import re

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[3]


def observed_categories(text):
    categories=[]
    if re.search(r'Response\s*\[502\]|assert\s+502\s*==|502\s+(?:Bad Gateway|Server Error)',text):
        categories.append('external_http_502_observed')
    if 'recursive dependency involving fixture' in text:
        categories.append('pytest_fixture_recursive_dependency')
    if 'must be callable' in text and 'pytest.raises' in text:
        categories.append('legacy_pytest_raises_api_incompatible')
    return categories


def diagnose(folder=HERE):
    summary=json.loads((folder/'summary.json').read_text(encoding='utf-8'))
    meter=json.loads((folder/'meter.json').read_text(encoding='utf-8')) if (folder/'meter.json').exists() else {'requests':[]}
    observations={}
    for instance,row in summary['rows'].items():
        if row.get('grade_status')!='preflight_failed':
            continue
        aggregate=Path(row['gold_report'])
        if not aggregate.is_file():
            observations[instance]={'gold_report':str(aggregate),'diagnosis':'grader process did not produce aggregate report'}
            continue
        run_id=aggregate.stem.split('.',1)[1]
        directory=ROOT/'logs/run_evaluation'/run_id/'gold'/instance
        output=directory/'test_output.txt'
        text=output.read_text(encoding='utf-8') if output.exists() else ''
        lines=text.splitlines()
        test_summary=next((line.strip('= ') for line in reversed(lines) if ' in ' in line and ' passed' in line),'')
        categories=observed_categories(text)
        detailed=json.loads((directory/'report.json').read_text(encoding='utf-8')) if (directory/'report.json').exists() else {}
        actual=detailed.get(instance,{})
        observations[instance]={'observed_error_categories':categories,
            'test_summary':test_summary,
            'test_counts':{name:int(count) for count,name in re.findall(r'(\d+) (failed|passed|xfailed|errors)',test_summary)},
            'reference_patch_applied':actual.get('patch_successfully_applied'),
            'official_resolved':actual.get('resolved'),
            'physical_model_calls':sum(r['instance_id']==instance for r in meter['requests']),
            'gold_report':str(aggregate),'test_output':str(output),
            'interpretation':'gold control failed in this environment; observations alone do not prove the reference patch is incorrect'}
    (folder/'preflight-diagnostics.json').write_text(json.dumps(observations,ensure_ascii=False,indent=2),encoding='utf-8')
    return observations


if __name__=='__main__':
    result=diagnose()
    print(json.dumps({k:{n:v.get(n) for n in ['test_counts','observed_error_categories','physical_model_calls']} for k,v in result.items()}))
