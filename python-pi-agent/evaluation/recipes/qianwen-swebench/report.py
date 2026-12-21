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
            if 'repair_accepted' in report:
                for key in ('repair_state','repair_reason','repair_accepted','repair_attempts',
                            'verifier_requests','role_requests','shadow_attempt','shadow_patch_sha256','prior_gate_rejection'):
                    row[key] = report.get(key)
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
               resolved_fraction_fixed=summary['resolved_instances']/len(rows))
valid=metrics['gold_preflight_passed']
metrics['resolved_fraction_gold_valid']=(summary['resolved_instances']/valid if valid else None) if summary['status']=='finished' else None
repair_rows = [r for r in rows if type(r.get('repair_accepted')) is bool]
if repair_rows:
    matrix = {action: {'resolved': 0, 'unresolved': 0} for action in ('accepted','blocked')}
    roles = collections.Counter(builder=0, verifier=0, compaction=0)
    recovered = 0
    for row in repair_rows:
        counts = row.get('role_requests')
        if counts:
            roles.update(counts)
        else:
            verifier = row.get('verifier_requests') or 0
            roles.update(verifier=verifier, builder=max(0,(row.get('consumed_requests') or 0)-verifier))
        if (row.get('grade_status') != 'graded' or row.get('tests_executed') is not True
                or type(row.get('resolved')) is not bool):
            continue
        action = 'accepted' if row['repair_accepted'] else 'blocked'
        verdict = 'resolved' if row['resolved'] else 'unresolved'
        matrix[action][verdict] += 1
        if row['repair_accepted'] and row['resolved'] and row.get('prior_gate_rejection'):
            recovered += 1
    accepted, blocked = matrix['accepted'], matrix['blocked']
    resolved = accepted['resolved'] + blocked['resolved']
    unresolved = accepted['unresolved'] + blocked['unresolved']
    total_calls = sum(roles.values())
    metrics['repair'] = {
        'confusion_matrix': matrix,
        'graded': resolved + unresolved,
        'excluded_ungraded': len(repair_rows) - resolved - unresolved,
        'true_rejects': blocked['unresolved'],
        'false_rejects': blocked['resolved'],
        'false_accepts': accepted['unresolved'],
        'resolved_after_rework': recovered,
        'false_reject_rate': blocked['resolved'] / resolved if resolved else None,
        'false_accept_rate': accepted['unresolved'] / unresolved if unresolved else None,
        'role_requests': dict(roles),
        'role_request_share': {k: v / total_calls if total_calls else None for k,v in roles.items()},
    }
report={'selection':selection,'summary':metrics,'rows':rows}
write_record(HERE/'analysis.json',report)
lines=[f'千问 DeepSeek · 固定 {len(rows)} 题子集评测',
       '代码 commit: '+selection['code_commit'],
       '数据: SWE-bench/SWE-bench_Lite / test / '+selection['source']['revision'],
       '范围以 selection.json 冻结题集为准。',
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
if repair_rows:
    lines += ['', 'Repair | Official Resolved | Official Unresolved',
              f"放行 | {accepted['resolved']} | {accepted['unresolved']}",
              f"拦截 | {blocked['resolved']} | {blocked['unresolved']}",
              f"真拦截 {blocked['unresolved']}，曾被拦截并在返工后放行且官方通过 {recovered}。",
              '仅判最后的合规补丁，无法确定旧补丁的官方结果。未执行判分的题目不进入矩阵。',
              '误拒率以官方通过数为分母，漏过率以官方未通过数为分母。空分母记为 null。']
lines+=['',json.dumps(report['summary'],ensure_ascii=False,indent=2)]
(HERE/'REPORT.txt').write_text('\n'.join(lines)+'\n',encoding='utf-8')
print(json.dumps({'finished':summary['finished_instances'],'resolved':summary['resolved_instances'],
    'execution_counts':dict(collections.Counter(r['execution_status'] for r in rows)),
    'formal_cost':summary['formal_cost_accounting'],'report':str(HERE/'REPORT.txt')},ensure_ascii=False))
