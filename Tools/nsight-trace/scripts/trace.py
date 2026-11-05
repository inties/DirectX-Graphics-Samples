"""Capture live Windows/DX12 traces and preserve native Nsight reports.

Uses argument arrays, named sessions, normal stop commands and persistent status.
The collector owns its timer; no agent polling is required to stop a timed capture.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import traceback
import uuid

import windows


def collector_environment():
    # Nsight embeds the launched process environment in its native report.
    names = ('SystemRoot', 'WINDIR', 'TEMP', 'TMP', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
             'ProgramFiles', 'ProgramFiles(x86)', 'ProgramW6432', 'ProgramData', 'COMSPEC',
             'USERNAME', 'USERDOMAIN', 'PROCESSOR_ARCHITECTURE', 'NUMBER_OF_PROCESSORS')
    env = {k: v for k, v in os.environ.items() if k.upper() in {n.upper() for n in names}}
    env['PATH'] = str(Path(os.environ['SystemRoot'])/'System32')
    return env


def save(path, value):
    temp = path.with_suffix(path.suffix + '.new')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temp, path)


def timestamp():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def discover(kind, override=None):
    if override:
        tool = Path(override).resolve()
        if not tool.is_file():
            raise ValueError(f'Tool does not exist: {tool}')
        return tool
    pattern = ('Nsight Systems */target-windows-x64/nsys.exe' if kind == 'systems'
               else 'Nsight Graphics */host/windows-desktop-nomad-x64/ngfx.exe')
    candidates = list((Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'NVIDIA Corporation').glob(pattern))
    if kind == 'systems':
        candidates += list((Path.home()/'.codex/tools').glob('nsight-systems-*/target-windows-x64/nsys.exe'))
    if candidates:
        import re
        return max(candidates, key=lambda p: tuple(map(int, re.findall(r'\d+', p.parts[-3 if kind == 'systems' else -4]))))
    raise ValueError(f'Nsight {kind} is not installed; supply --tool with an installed executable.')


def command(cmd, log, cwd=None, timeout=120):
    with log.open('ab') as stream:
        stream.write(('\n' + subprocess.list2cmdline(list(map(str, cmd))) + '\n').encode('utf-8'))
        stream.flush()
        result = subprocess.run(list(map(str, cmd)), cwd=cwd, stdout=stream,
                                stderr=subprocess.STDOUT, timeout=timeout, env=collector_environment())
    if result.returncode:
        raise RuntimeError(f'{Path(cmd[0]).name} exited {result.returncode}; see {log}')


def identity_for_launch(exe, before):
    candidates = [p for p in windows.processes() if Path(p['exe']) == exe and p['pid'] not in before]
    if len(candidates) != 1:
        raise RuntimeError(f'Expected one newly launched {exe.name}, found {len(candidates)}. Use a direct executable or attach to its actual PID.')
    return candidates[0]


def collect(request):
    run = Path(request['run_dir'])
    work = Path(request['work_dir'])
    work.mkdir(parents=True, exist_ok=True)
    meta = {'schema_version': 1, 'capture_id': run.name, 'state': 'preflight', 'created_utc': timestamp(),
            'request': request, 'worker_pid': os.getpid(), 'commands_log': str(work/'commands.log'),
            'limitations': []}
    def state(value, **extra):
        meta.update(state=value, updated_utc=timestamp(), **extra)
        save(run/'capture.json', meta)
    session = 'trace_' + uuid.uuid4().hex[:14]
    profile = None
    log_stream = None
    try:
        if not windows.administrator():
            raise RuntimeError('Windows Nsight collection requires an administrator token. Run with --elevate.')
        if shutil.disk_usage(run).free < 2 * 1024**3:
            raise RuntimeError('Less than 2 GiB free on the result volume.')
        tool = discover(request['backend'], request.get('tool'))
        duration = request.get('duration')
        if duration is not None and not 0 < duration <= 300:
            raise ValueError('Duration must be > 0 and <= 300 seconds. Longer uninterrupted traces are outside the validated Nsight collection range.')
        target = windows.process_info(request['pid']) if request.get('pid') else None
        exe = Path(target['exe'] if target else request['exe']).resolve()
        if not exe.is_file():
            raise ValueError(f'Executable not found: {exe}')
        cwd = Path(request.get('cwd') or exe.parent).resolve()
        if not cwd.is_dir():
            raise ValueError(f'Working directory not found: {cwd}')
        version = subprocess.run([str(tool), '--version'], capture_output=True, timeout=15).stdout.decode('utf-8', 'replace').strip()
        meta.update(tool=str(tool), tool_version=version, session=session,
                    target=target, executable_sha256=hashlib.sha256(exe.read_bytes()).hexdigest(),
                    symbols=str(exe.with_suffix('.pdb')) if exe.with_suffix('.pdb').exists() else None)
        before = {p['pid'] for p in windows.processes()}
        state('preparing')
        if request['backend'] == 'graphics':
            collect_graphics(request, meta, state, tool, exe, cwd, work, before)
            return
        cmd = [str(tool), 'profile', '--session-new='+session, '--start-later=true',
               '--trace=dx12-annotations,wddm', '--dx12-gpu-workload=batch', '--dx12-wait-calls=true',
               '--sample='+('system-wide' if target else 'process-tree'),
               '--cpuctxsw='+('system-wide' if target else 'process-tree'),
               '--sampling-frequency='+str(request['sampling_hz']), '--resolve-symbols='+str(request.get('resolve_symbols', False)).lower(),
               '--debug-symbols=.', '--kill=false', '--output='+str(run/'capture')]
        if target:
            cmd += ['--system-wide=true']
            meta['limitations'].append('Attach uses system-wide collectors. The report filters target events by PID; the native trace can contain other processes.')
        else:
            cmd += [str(exe), *request['app_args']]
        log_stream = (work/'collect.log').open('wb')
        meta['profile_command'] = cmd
        profile = subprocess.Popen(cmd, cwd=cwd, stdout=log_stream, stderr=subprocess.STDOUT, env=collector_environment())
        meta['collector_pid'] = profile.pid
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if profile.poll() is not None:
                raise RuntimeError(f'Profiler exited before ready ({profile.returncode}); see {work / "collect.log"}')
            result = subprocess.run([str(tool), 'sessions', 'list'], capture_output=True, timeout=15)
            if session.encode() in result.stdout:
                if target is None:
                    try:
                        target = identity_for_launch(exe, before)
                    except RuntimeError:
                        time.sleep(.5)
                        continue
                break
            time.sleep(.5)
        else:
            raise TimeoutError('Profiler session did not become ready within 60 seconds.')
        meta['target'] = target
        state('ready', ready_utc=timestamp())
        if request['wait_start']:
            deadline = time.monotonic() + request['prepare_timeout']
            while not (run/'start.request').exists():
                if (run/'stop.request').exists():
                    raise RuntimeError('Capture was stopped before recording started.')
                if time.monotonic() > deadline:
                    raise TimeoutError('Waiting for start exceeded --prepare-timeout.')
                if not windows.same_process(target):
                    raise RuntimeError('Target exited while waiting for start.')
                time.sleep(.1)
        if request['delay']:
            time.sleep(request['delay'])
        command([tool, 'start', '--session='+session], work/'commands.log', cwd=cwd, timeout=30)
        started = time.monotonic()
        state('recording', start_utc=timestamp())
        # A watchdog is also required for manual captures, to bound profiler buffers.
        limit = duration or 300
        while time.monotonic() - started < limit:
            if (run/'stop.request').exists():
                break
            if not windows.same_process(target):
                meta['limitations'].append('Target exited during collection.')
                break
            if profile.poll() is not None:
                raise RuntimeError('Profiler exited unexpectedly during collection.')
            time.sleep(.1)
        elapsed = time.monotonic() - started
        meta['stop_reason'] = ('requested' if (run/'stop.request').exists() else 'duration' if duration else 'watchdog')
        if not duration and meta['stop_reason'] == 'watchdog':
            meta['limitations'].append('Manual capture reached the 300 second watchdog.')
        state('finalizing', requested_recording_s=elapsed, stop_utc=timestamp())
        command([tool, 'stop', '--session='+session], work/'commands.log', cwd=cwd, timeout=240)
        # --kill=false can keep the launcher alive until the game exits. The
        # completed stop command, not launcher lifetime, finalizes the report.
        if profile.poll() not in (None,0):
            raise RuntimeError(f'Capture finalization failed ({profile.returncode}).')
        native = run/'capture.nsys-rep'
        if not native.is_file() or not native.stat().st_size:
            raise RuntimeError('Nsight did not produce a nonempty native report.')
        state('exporting', native_files=[native.name], native_bytes=native.stat().st_size,
              target_alive_after_capture=windows.same_process(target))
        db = work/'capture.sqlite'
        command([tool, 'export', '--type=sqlite', '--output='+str(db), native], work/'export.log', timeout=300)
        meta['sqlite'] = str(db)
        state('analyzing')
        from report import analyze_systems, write_report
        analysis = analyze_systems(db, meta)
        save(run/'analysis.json', analysis)
        write_report(run, meta, analysis)
        state('complete', quality=analysis['quality'], native_parse_verified=True,
              analysis_file='analysis.json', report_file='report.html',
              target_alive_at_completion=windows.same_process(target))
    except Exception as error:
        state('failed', error=str(error), traceback=traceback.format_exc())
        # Preserve an inspectable failure report and every native artifact already written.
        from report import write_report
        write_report(run, meta, {'quality': {'status': 'failed', 'errors': [str(error)], 'warnings': []}, 'findings': [], 'timeline': []})
    finally:
        if profile is not None and profile.poll() is None:
            try:
                command([str(meta.get('tool')), 'shutdown', '--session='+session, '--kill=false'], work/'cleanup.log', timeout=30)
            except Exception as error:
                meta['cleanup_error'] = str(error)
        if meta.get('target'):
            meta['target_alive_after_cleanup'] = windows.same_process(meta['target'])
        save(run/'capture.json',meta)
        if log_stream:
            log_stream.close()


def collect_graphics(request, meta, state, tool, exe, cwd, work, before):
    duration = request.get('duration')
    if not duration:
        raise ValueError('GPU Trace requires a bounded --duration; use Systems for manual long captures.')
    if request['wait_start']:
        raise ValueError('Use --hotkey for interactive GPU Trace; an external start request is not a GPU Trace SDK trigger.')
    cmd = [str(tool), '--activity=GPU Trace Profiler', '--platform=Windows (x86_64)',
           '--output-dir='+str(Path(request['run_dir'])), '--max-duration-ms='+str(round(duration*1000)),
           '--allocated-timestamps=2000000', '--auto-export', '--set-gpu-clocks=unaltered']
    if request.get('hotkey'):
        cmd += ['--start-after-hotkey']
    else:
        cmd += ['--start-after-ms='+str(round(request['delay']*1000))]
    if request.get('pid'):
        cmd += ['--attach-pid='+str(request['pid'])]
    else:
        cmd += ['--exe='+str(exe), '--dir='+str(cwd), '--args='+subprocess.list2cmdline(request['app_args'])]
    if request.get('redirect_adapter'):
        cmd += ['--env=GPUTRACE_D3D12_REDIRECT_DUPLICATE_DXGI_ADAPTER=1']
    meta['profile_command'] = cmd
    state('recording', start_utc=timestamp())
    command(cmd, work/'collect.log', cwd, timeout=max(240, duration+request['delay']+120))
    native = list(Path(request['run_dir']).glob('*.ngfx-gputrace'))
    if len(native) != 1:
        raise RuntimeError('Expected one native GPU Trace artifact.')
    from report import analyze_graphics, write_report
    analysis = analyze_graphics(Path(request['run_dir']), meta)
    save(Path(request['run_dir'])/'analysis.json', analysis)
    write_report(Path(request['run_dir']), meta, analysis)
    state('complete', quality=analysis['quality'], native_files=[native[0].name],
          report_file='report.html', native_parse_verified=analysis.get('export_verified', False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    check = sub.add_parser('doctor')
    check.add_argument('--tool')
    sub.add_parser('list')
    run = sub.add_parser('run')
    target = run.add_mutually_exclusive_group(required=True)
    target.add_argument('--pid', type=int)
    target.add_argument('--exe')
    run.add_argument('--app-arg', action='append', default=[])
    run.add_argument('--cwd')
    end = run.add_mutually_exclusive_group(required=True)
    end.add_argument('--duration', type=float)
    end.add_argument('--manual-stop', action='store_true')
    run.add_argument('--wait-start', action='store_true')
    run.add_argument('--delay', type=float, default=0)
    run.add_argument('--prepare-timeout', type=float, default=600)
    run.add_argument('--sampling-hz', type=int, choices=[100, 1000], default=100)
    run.add_argument('--resolve-symbols', action='store_true')
    run.add_argument('--backend', choices=['systems', 'graphics'], default='systems')
    run.add_argument('--hotkey', action='store_true')
    run.add_argument('--redirect-adapter', action='store_true')
    run.add_argument('--tool')
    run.add_argument('--output-root', type=Path, default=Path.cwd()/'outputs/nsight')
    run.add_argument('--work-root', type=Path, default=Path.cwd()/'tmp/nsight-trace')
    run.add_argument('--elevate', action='store_true')
    for action in ('start', 'stop', 'status', 'open'):
        p = sub.add_parser(action)
        p.add_argument('run_dir', type=Path)
    worker = sub.add_parser('_worker')
    worker.add_argument('request', type=Path)
    opts = parser.parse_args()
    if opts.action == 'list':
        print(json.dumps(windows.processes(), ensure_ascii=False, indent=2))
    elif opts.action == 'doctor':
        tool = discover('systems', opts.tool)
        print(json.dumps({'tool': str(tool), 'administrator': windows.administrator()}, indent=2))
        subprocess.run([str(tool), 'status', '--environment'], check=True)
    elif opts.action in ('start', 'stop'):
        meta = json.loads((opts.run_dir/'capture.json').read_text(encoding='utf-8'))
        allowed = ('ready',) if opts.action == 'start' else ('ready', 'recording')
        if meta['state'] not in allowed:
            raise ValueError(f'Cannot {opts.action} a {meta["state"]} capture.')
        (opts.run_dir/(opts.action+'.request')).touch(exist_ok=False)
        print(opts.action + ' requested')
    elif opts.action == 'status':
        print((opts.run_dir/'capture.json').read_text(encoding='utf-8'))
    elif opts.action == 'open':
        meta = json.loads((opts.run_dir/'capture.json').read_text(encoding='utf-8'))
        tool = Path(meta['tool'])
        ui = tool.parent.parent/'host-windows-x64/nsys-ui.exe' if meta['request']['backend']=='systems' else tool.with_name('ngfx-ui.exe')
        subprocess.Popen([str(ui), str((opts.run_dir/meta['native_files'][0]).resolve())])
    elif opts.action == '_worker':
        collect(json.loads(opts.request.read_text(encoding='utf-8')))
    else:
        capture_id = dt.datetime.now().strftime('%Y%m%d-%H%M%S-') + uuid.uuid4().hex[:6]
        run_dir = opts.output_root.resolve()/capture_id
        run_dir.mkdir(parents=True, exist_ok=False)
        request = vars(opts).copy()
        request.update(run_dir=str(run_dir), work_dir=str(opts.work_root.resolve()/capture_id), app_args=opts.app_arg)
        request = {k: str(v) if isinstance(v, Path) else v for k, v in request.items()}
        if request.get('exe'):
            request['exe'] = str(Path(request['exe']).resolve())
        save(run_dir/'request.json', request)
        print(json.dumps({'run_dir': str(run_dir)}, ensure_ascii=False), flush=True)
        if opts.elevate and not windows.administrator():
            windows.elevate(run_dir/'request.json')
            deadline = time.monotonic()+60
            while not (run_dir/'capture.json').exists():
                if time.monotonic() > deadline:
                    raise TimeoutError('Elevated worker did not start. Check Windows consent.')
                time.sleep(.2)
            print('Elevated collector started. Use status/start/stop with this run_dir.', flush=True)
        else:
            collect(request)
            meta = json.loads((run_dir/'capture.json').read_text(encoding='utf-8'))
            print(json.dumps({'state': meta['state'], 'quality': meta.get('quality'), 'error': meta.get('error')}, ensure_ascii=False))
            return 1 if meta['state']=='failed' or meta.get('quality',{}).get('status')=='failed' else 0
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
