"""Read exported Nsight data without modifying the native trace."""
import argparse
import csv
import html
import json
import math
from pathlib import Path
import sqlite3
from collections import Counter, defaultdict


def stats(values):
    values = sorted(values)
    if not values:
        return None
    return {'count': len(values), 'mean': sum(values)/len(values), 'p50': values[math.ceil(len(values)*.5)-1],
            'p95': values[math.ceil(len(values)*.95)-1], 'p99': values[math.ceil(len(values)*.99)-1], 'max': values[-1]}


def union_duration(intervals):
    total, left, right = 0, None, None
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if left is None:
            left, right = start, end
        elif start > right:
            total += right-left
            left, right = start, end
        else:
            right = max(right, end)
    return total + (right-left if left is not None else 0)


def analyze_systems(path, meta):
    con = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    cols = {t: {r[1] for r in con.execute(f'PRAGMA table_info("{t}")')} for t in tables}
    strings = dict(con.execute('SELECT id,value FROM StringIds')) if 'StringIds' in tables else {}
    pid = meta['target']['pid']
    def predicate(t):
        if 'globalTid' in cols[t]:
            return f'((globalTid >> 24) & 16777215)={pid}'
        if 'globalPid' in cols[t]:
            return f'((globalPid >> 24) & 16777215)={pid}'
        return '1=0'
    diagnostics = [dict(r) for r in con.execute('SELECT * FROM DIAGNOSTIC_EVENT')] if 'DIAGNOSTIC_EVENT' in tables else []
    begins = [r['timestamp'] for r in diagnostics if r['text']=='Profiling has started.']
    ends = [r['timestamp'] for r in diagnostics if r['text']=='Profiling has stopped.']
    start = min(begins) if begins else 0
    end = max(ends) if ends else 0
    errors, warnings = [], list(meta.get('limitations', []))
    timeline = []
    api_rows = []
    for table in ('DX12_API', 'DXGI_API'):
        if table in tables:
            api_rows += [dict(r) for r in con.execute(f'SELECT * FROM "{table}" WHERE {predicate(table)} AND end>=0 ORDER BY start')]
    if not end and api_rows:
        end = max(r['end'] for r in api_rows)
        warnings.append('Profiler stop timestamp unavailable; coverage is estimated from target events.')
    span = max(0, (end-start)/1e9)
    expected = meta.get('requested_recording_s', meta['request'].get('duration'))
    if not span:
        errors.append('No valid profiler recording interval.')
    elif expected and span < expected-max(.5, expected*.05):
        errors.append(f'Actual recording span {span:.3f}s is shorter than requested {expected:.3f}s.')
    api_rows = [r for r in api_rows if r['end'] >= start and r['start'] <= end]
    api_counts = Counter()
    presents = defaultdict(list)
    gpu_rows = []
    markers = []
    for row in api_rows:
        name = strings.get(row.get('nameId'), '')
        row['name'] = name
        api_counts[name] += 1
        if 'Present' in name and row['end'] > row['start']:
            presents[str(row.get('longContextId', 'main'))].append(row['start'])
    for table in tables:
        if table == 'DX12_WORKLOAD':
            if {'start','end'}.issubset(cols[table]):
                gpu_rows += [dict(r) for r in con.execute(f'SELECT * FROM "{table}" WHERE {predicate(table)} AND end>{start} AND start<{end}')]
    # Keep per-queue durations separate; overlapping work on different queues is not summed.
    queues = defaultdict(list)
    for row in gpu_rows:
        if row['end'] <= row['start']:
            continue
        key = str(row.get('longContextId', row.get('shortContextId', row.get('queueId', 'GPU'))))
        queues[key].append((max(start,row['start']), min(end,row['end'])))
        label = row.get('name') or strings.get(row.get('textId'), 'GPU workload')
        timeline.append({'start_s':(row['start']-start)/1e9, 'end_s':(row['end']-start)/1e9,
                         'kind':'gpu', 'lane':'GPU '+key, 'label':label})
    if not api_rows:
        errors.append('No DX12 API events for the target process; attachment or graphics injection did not succeed.')
    if not gpu_rows:
        errors.append('No target DX12 GPU execution events. WDDM queue submission data alone does not satisfy GPU timing validation.')
    samples = 0
    cpu_hotspots = []
    if 'COMPOSITE_EVENTS' in tables:
        samples = con.execute(f'SELECT COUNT(*) FROM COMPOSITE_EVENTS WHERE {predicate("COMPOSITE_EVENTS")} AND cpuCycles=1 AND start BETWEEN ? AND ?', (start,end)).fetchone()[0]
        if samples and 'SAMPLING_CALLCHAINS' in tables:
            query = f'''SELECT s.symbol, s.module, COUNT(DISTINCT c.id) AS n
                FROM COMPOSITE_EVENTS c CROSS JOIN SAMPLING_CALLCHAINS s ON s.id=c.id
                WHERE ((c.globalTid>>24)&16777215)=? AND c.cpuCycles=1 AND c.start BETWEEN ? AND ?
                GROUP BY s.symbol,s.module ORDER BY n DESC LIMIT 30'''
            for row in con.execute(query, (pid,start,end)):
                cpu_hotspots.append({'name': strings.get(row['symbol'], '<unresolved>'),
                    'module':strings.get(row['module'], ''), 'samples':row['n'],
                    'sample_pct':100*row['n']/samples})
    if not samples:
        errors.append('No CPU samples for the target process.')
    elif not cpu_hotspots or all(x['name'].startswith('<') for x in cpu_hotspots):
        warnings.append('CPU symbols unresolved; function-level attribution is limited.')
    if not meta['request'].get('resolve_symbols'):
        warnings.append('CPU symbol resolution was disabled for bounded capture finalization; load matching symbols in Nsight for function-level attribution.')
    cpu_intervals = defaultdict(list)
    if 'SCHED_EVENTS' in tables:
        query = f'''SELECT start, LEAD(start) OVER (PARTITION BY globalTid ORDER BY start) AS stop,
                    globalTid,isSchedIn FROM SCHED_EVENTS WHERE {predicate('SCHED_EVENTS')}'''
        for row in con.execute(query):
            if row['isSchedIn'] and row['stop'] and row['stop']>start and row['start']<end:
                cpu_intervals[row['globalTid'] & 0xffffff].append((max(start,row['start']),min(end,row['stop'])))
    threads = [{'tid':tid, 'running_ms':union_duration(rows)/1e6} for tid,rows in cpu_intervals.items()]
    threads.sort(key=lambda x:x['running_ms'], reverse=True)
    for thread in threads[:8]:
        tid = thread['tid']
        for left,right in cpu_intervals[tid]:
            timeline.append({'start_s':(left-start)/1e9, 'end_s':(right-start)/1e9,
                             'kind':'cpu', 'lane':'CPU TID '+str(tid), 'label':'Scheduled on CPU'})
    if not threads:
        errors.append('No CPU scheduling intervals for the target process.')
    # Nsight's official gfx_hotspot loader uses DxgKrnl Present ETW events for
    # CPU frame boundaries. These are OS Present boundaries, not display latency.
    if not presents and {'ETW_EVENTS','GENERIC_EVENT_TYPES'}.issubset(tables):
        query = '''SELECT e.timestamp,e.globalTid,e.opcode,e.data,g.etwProviderNameId
                   FROM ETW_EVENTS e JOIN GENERIC_EVENT_TYPES g ON e.typeId=g.typeId
                   WHERE ((e.globalTid>>24)&16777215)=? AND e.timestamp BETWEEN ? AND ?
                     AND g.etwTaskNameId IN (SELECT id FROM StringIds WHERE value='Present')
                   ORDER BY e.timestamp'''
        for row in con.execute(query,(pid,start,end)):
            provider=strings.get(row['etwProviderNameId'],'')
            if (provider=='Microsoft-Windows-DxgKrnl' and row['opcode']==0) or (provider=='Microsoft-Windows-DXGI' and row['opcode']==1):
                payload=json.loads(row['data'])
                if 'DXGI_PRESENT_TEST' in str(payload.get('Flags','')):
                    continue
                key=provider+':'+str(payload.get('pSwapChain',payload.get('hWindow','main')))
                presents[key].append(row['timestamp'])
    relevant_diagnostics = []
    for row in diagnostics:
        owner = (row.get('globalPid',0) >> 24)&0xffffff
        if owner not in (0,pid):
            continue
        if row['severity'] >= 2:
            relevant_diagnostics.append({'text':row['text'], 'severity':row['severity'],
                                         'time_s':(row['timestamp']-start)/1e9})
            text = row['text'].lower()
            if any(x in text for x in ('discarded','lost','dropped','buffer overflow')):
                errors.append(row['text'])
            elif not any(x in text for x in ('nvtx','os runtime libraries','system profiling might','windows performance toolkit')):
                warnings.append(row['text'])
    frames = []
    frame_source = None
    if presents:
        frame_source, points = max(presents.items(), key=lambda x:len(x[1]))
        points = sorted(set(points))
        frames = [{'start_s':(a-start)/1e9, 'end_s':(b-start)/1e9, 'ms':(b-a)/1e6}
                  for a,b in zip(points,points[1:]) if start<=a<b<=end]
    if not frames:
        warnings.append('No validated Present boundaries. Frame percentiles are unavailable; API submission intervals are not substituted for frames.')
    quality = {'status':'failed' if errors else 'limited' if warnings else 'passed',
               'errors':list(dict.fromkeys(errors)), 'warnings':list(dict.fromkeys(warnings)),
               'native_parse_verified':True, 'actual_duration_s':span,
               'target_api_events':len(api_rows), 'target_gpu_events':len(gpu_rows),
               'cpu_samples':samples, 'cpu_threads':len(threads),
               'loss_check':'failed' if any('discard' in x.lower() or 'lost' in x.lower() for x in errors) else 'diagnostics_checked'}
    queue_summary = [{'queue':k, 'busy_ms':union_duration(v)/1e6,
                      'busy_pct':100*union_duration(v)/(end-start) if end>start else 0,
                      'events':len(v)} for k,v in queues.items()]
    findings = []
    if quality['status']=='failed':
        findings.append({'title':'采集未通过完整性检查', 'evidence':quality['errors'], 'certainty':'确定'})
    elif frames:
        worst = max(frames,key=lambda x:x['ms'])
        findings.append({'title':f'最慢帧间隔 {worst["ms"]:.2f} ms', 'start_s':worst['start_s'],
                         'end_s':worst['end_s'], 'evidence':['基于同一交换链相邻 Present 起点；不能仅凭此归因 CPU 或 GPU。'], 'certainty':'观测事实'})
    findings.append({'title':'CPU 热点属于采样统计，队列执行属于事件计时。',
                     'evidence':['线程运行区间与 GPU 队列时间允许重叠；不能直接相加为整帧耗时。'], 'certainty':'口径'})
    con.close()
    return {'schema_version':1, 'backend':'systems', 'quality':quality,
            'time_origin_ns':start, 'trace_end_ns':end, 'duration_s':span,
            'target_pid':pid, 'findings':findings, 'frame_stats_ms':stats([f['ms'] for f in frames]),
            'frame_source':frame_source, 'frames':frames, 'slow_frames':sorted(frames,key=lambda x:x['ms'],reverse=True)[:30],
            'threads':threads, 'queues':queue_summary, 'cpu_hotspots':cpu_hotspots,
            'api_counts':dict(api_counts.most_common(30)), 'diagnostics':relevant_diagnostics,
            'timeline':timeline}


def analyze_graphics(run, meta):
    tables = list(run.rglob('D3DPERF_EVENTS.xls'))
    passes = []
    for table in tables:
        with table.open(encoding='utf-8-sig') as inp:
            rows = list(csv.reader(inp,delimiter='\t'))
        for row in rows[1:]:
            if not row or not row[0].strip(): continue
            values = []
            for value in row[1:]:
                try: values.append(float(value))
                except ValueError: pass
            if values:
                passes.append({'name':row[0].strip(), 'depth':(len(row[0])-len(row[0].lstrip()))//8,
                               'frame_ms':values, 'mean_ms':sum(values)/len(values)})
    errors = [] if passes else ['No exported GPU marker timing table. Native trace must be checked in Nsight.']
    return {'schema_version':1, 'backend':'graphics', 'quality':{
        'status':'failed' if errors else 'limited', 'errors':errors,
        'warnings':['GPU Trace marker tables do not prove continuous time coverage. Inspect the native timeline; per-draw export is not inferred from marker timing.']},
        'passes':passes, 'export_verified':bool(passes), 'timeline':[],
        'findings':[{'title':'GPU Trace 原生文件与阶段统计已保留', 'evidence':['嵌套阶段不能直接相加。实际时长仍需在原生时间线核对。'], 'certainty':'受限'}]}


def write_report(run, meta, data):
    template = Path(__file__).parent.parent/'assets/report.html'
    # Keep the full-resolution normalized evidence in analysis.json. Overview bins
    # merge intervals per lane so overlap never produces >100% lane occupancy.
    overview = dict(data)
    span = data.get('duration_s',0)
    lanes = defaultdict(list)
    for event in data.get('timeline',[]):
        lanes[(event['lane'],event['kind'])].append((event['start_s'],event['end_s']))
    bins = min(1200,max(1,math.ceil(span*20)))
    series = []
    if span:
        width = span/bins
        for (lane,kind), intervals in lanes.items():
            merged = []
            for left,right in sorted(intervals):
                if merged and left<=merged[-1][1]: merged[-1][1]=max(right,merged[-1][1])
                else: merged.append([left,right])
            values = [0.0]*bins
            for left,right in merged:
                for i in range(max(0,int(left/width)),min(bins,int(right/width)+1)):
                    values[i] += max(0,min(right,(i+1)*width)-max(left,i*width))/width*100
            series.append({'name':lane,'kind':kind,'values':values})
    overview.pop('timeline',None)
    overview['series']=series
    overview['capture']={k:v for k,v in meta.items() if k not in ('traceback',)}
    overview['native_files']=meta.get('native_files') or [p.name for p in run.glob('*.nsys-rep')] + [p.name for p in run.glob('*.ngfx-gputrace')]
    payload=json.dumps(overview,ensure_ascii=False).replace('<','\\u003c')
    rendered=template.read_text(encoding='utf-8').replace('__DATA__',payload).replace('__CAPTURE_ID__',html.escape(run.name))
    (run/'report.html').write_text(rendered,encoding='utf-8')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('run_dir',type=Path)
    opts=p.parse_args()
    meta=json.loads((opts.run_dir/'capture.json').read_text(encoding='utf-8'))
    analysis=(analyze_systems(Path(meta['sqlite']),meta) if meta['request']['backend']=='systems' else analyze_graphics(opts.run_dir,meta))
    (opts.run_dir/'analysis.json').write_text(json.dumps(analysis,ensure_ascii=False,indent=2),encoding='utf-8')
    write_report(opts.run_dir,meta,analysis)
    print(json.dumps(analysis['quality'],ensure_ascii=False))


if __name__=='__main__': main()
