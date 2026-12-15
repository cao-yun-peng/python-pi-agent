"""Read saved formal evidence only; never call models or alter verdicts."""
import collections
import json
from pathlib import Path
from pi_agent_py.application.evaluation.batch import read_record, write_record

HERE=Path(__file__).resolve().parent
selection=read_record(HERE/'selection.json')
policy=read_record(HERE/'policy.json')
summary=read_record(HERE/'summary.json')
meter=read_record(HERE/'meter.json') if (HERE/'meter.json').exists() else {'requests':[]}
rows=[]
for selected in selection['selected']:
    instance=selected['instance_id']
    row=dict(summary['rows'][instance])
    requests=[r for r in meter['requests'] if r['instance_id']==instance]
    row['logical_requests_started']=len({r['request_id'] for r in requests})
    row['physical_requests_started']=len(requests)
    row['max_output_tokens']=max((r.get('usage',{}).get('output_tokens',0) for r in requests),default=0)
    row['length_finishes']=sum(r.get('finish_reason')=='length' for r in requests)
    row['physical_errors']=dict(collections.Counter(r['error_type'] for r in requests if 'error_type' in r))
    row['missing_usage_calls']=sum('usage' not in r for r in requests)
    row['requested_retry_limit']=policy.get('retry_attempts', 3)
    if row.get('case_path'):
        path=Path(row['case_path'])/'report.json'
        if path.exists():
            report=read_record(path)
            row['termination_error_type']=report.get('error_type')
            row['partial_patch_error_type']=report.get('patch_error_type')
            row['agent_duration_seconds']=report.get('duration_seconds')
            row['logical_request_attempts']=report.get('consumed_requests')
            row['tool_calls']=report.get('event_counts',{}).get('tool_execution_started',0)
            if report.get('error_type')=='FormalBudgetExceeded':
                row['stop_reason']='case_cost_guard'
            verification=report.get('verification',{})
            row['self_verification_status']=verification.get('status')
            row['self_verification_attempts']=len(verification.get('attempts',[]))
            row['current_patch_verified']=verification.get('current_patch_verified')
            session=Path(row['case_path'])/report.get('latest_segment', '.')/'session.jsonl'
            if session.exists():
                events=[json.loads(line) for line in session.read_text(encoding='utf-8').splitlines()]
                messages=[event['message'] for event in events if isinstance(event.get('message'),dict)]
                timed_out=[i for i,m in enumerate(messages) if m.get('role')=='tool'
                           and isinstance(m.get('structured_content'),dict)
                           and m['structured_content'].get('timed_out') is True]
                row['tool_timeouts']=len(timed_out)
                row['tool_timeouts_with_followup']=sum(any(m.get('role')=='assistant' for m in messages[i+1:]) for i in timed_out)
    rows.append(row)
metrics={k:v for k,v in summary.items() if k!='rows'}
if meter.get('totals'):
    metrics['formal_cost_accounting']=meter['totals']
    metrics['combined_budget_accounted_cny']=round(meter['totals']['budget_accounted_cny']+summary['prior_calibration_accounted_cny'],6)
prefix_breaks_by_reason=collections.Counter()
prefix_break_recomputed_by_reason=collections.Counter()
prefix_break_recomputed_total=0
for row in rows:
    diag=row.get('trajectory_diagnostics')
    if isinstance(diag,dict):
        if isinstance(diag.get('prefix_breaks_by_reason'),dict):
            prefix_breaks_by_reason.update(diag['prefix_breaks_by_reason'])
        if isinstance(diag.get('prefix_break_recomputed_tokens_by_reason'),dict):
            prefix_break_recomputed_by_reason.update(diag['prefix_break_recomputed_tokens_by_reason'])
        if isinstance(diag.get('prefix_break_recomputed_input_tokens'),int):
            prefix_break_recomputed_total+=diag['prefix_break_recomputed_input_tokens']
metrics.update(gold_preflight_passed=sum(r.get('gold_passed') is True for r in rows),
               gold_preflight_failed=sum(r.get('grade_status')=='preflight_failed' for r in rows),
               model_executed_instances=sum(r['physical_requests_started']>0 for r in rows),
               red_green_verified_instances=sum(r.get('current_patch_verified') is True for r in rows),
               total_tool_calls=sum(r.get('tool_calls',0) for r in rows),
               tool_timeouts=sum(r.get('tool_timeouts',0) for r in rows),
               tool_timeouts_with_followup=sum(r.get('tool_timeouts_with_followup',0) for r in rows),
               case_cost_guard_stops=sum(r.get('stop_reason')=='case_cost_guard' for r in rows),
               output_length_finishes=sum(r['length_finishes'] for r in rows),
               prefix_breaks_by_reason=dict(sorted(prefix_breaks_by_reason.items())),
               prefix_break_recomputed_input_tokens=prefix_break_recomputed_total,
               prefix_break_recomputed_tokens_by_reason=dict(sorted(prefix_break_recomputed_by_reason.items())),
               resolved_fraction_fixed=summary['resolved_instances']/10)
valid=metrics['gold_preflight_passed']
metrics['resolved_fraction_gold_valid']=(summary['resolved_instances']/valid if valid else None) if summary['status']=='finished' else None
report={'selection':selection,'summary':metrics,'rows':rows}
write_record(HERE/'analysis.json',report)
lines=['千问 DeepSeek：固定十题正式子集评测',
       '代码 commit: '+selection['code_commit'],
       '数据: SWE-bench/SWE-bench_Lite / test / '+selection['source']['revision'],
       '范围: Requests/Pytest/Sphinx/Flask 分层抽样，固定种子20261124；不是全量成绩。',
       f"每题一次尝试；{policy['max_requests']}次逻辑请求/{policy['timeout_seconds']}秒/输出上限{selection['max_tokens']}/verification {policy['verification_timeout_seconds']}秒；失败不替换。",
       '耗时为Agent任务执行时间（含工具），不含镜像准备、gold预检和独立官方判分。',
       '计费: 双口径输出（保守记账不计缓存优惠用于预算护栏；缓存真实口径按冻结缓存价估算，实际以账单为准）。','',
       '编号 | 任务 | 执行状态 | 官方判分 | 逻辑/物理请求 | 耗时秒 | 缓存命中率 | 保守记账元 | 缓存真实元']
for row in rows:
    accounting=row.get('physical_cost_accounting',{})
    cost=accounting.get('budget_accounted_cny',0)
    cache_cost=accounting.get('reported_cache_aware_estimate_cny',cost)
    hit_ratio=accounting.get('cache_hit_ratio',0.0)
    if row.get('grade_status')=='preflight_failed':
        verdict='预检失败，未评模型'
    elif row.get('execution_status')=='environment_preparation_failed':
        verdict='镜像准备失败，未评模型'
    elif row['physical_requests_started']==0 and not row.get('finished'):
        verdict='等待执行'
    else:
        verdict='通过' if row.get('resolved') is True else ('未通过' if row.get('resolved') is False else '未判分')
    execution='预算护栏停止' if row.get('stop_reason')=='case_cost_guard' else row['execution_status']
    lines.append(f"{row['index']} | {row['instance_id']} | {execution} | {verdict} | "
                 f"{row['logical_requests_started']}/{row['physical_requests_started']} | {row.get('duration_seconds')} | "
                 f"{hit_ratio:.1%} | {cost:.4f} | {cache_cost:.4f}")
lines+=['',json.dumps(report['summary'],ensure_ascii=False,indent=2)]
(HERE/'REPORT.txt').write_text('\n'.join(lines)+'\n',encoding='utf-8')
print(json.dumps({'finished':summary['finished_instances'],'resolved':summary['resolved_instances'],
    'execution_counts':dict(collections.Counter(r['execution_status'] for r in rows)),
    'formal_cost':summary['formal_cost_accounting'],'report':str(HERE/'REPORT.txt')},ensure_ascii=False))
