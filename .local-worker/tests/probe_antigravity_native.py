"""Opt-in native acceptance using the worker entry point and a disposable Git repo.

Each edit or after-send cancellation can consume native account quota. The
operator chooses one case. State, catalog and task records all use the fixture.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import antigravity_worker as agy
import endpoint_access
import execution_endpoints
import panel_server
import task_workspace


def git(project, *args):
    result = task_workspace._git(project, *args)
    if result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()


def agy_processes():
    result = subprocess.run(['tasklist.exe', '/NH', '/FO', 'CSV', '/FI', 'IMAGENAME eq agy.exe'],
                            capture_output=True, text=True, check=True, errors='replace')
    return {int(row.split('"')[3]) for row in result.stdout.splitlines() if row.startswith('"agy.exe"')}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_case(root, case, settings, model_id):
    project = root / 'repo'
    project.mkdir()
    git(project, 'init', '--quiet', '--template=')
    git(project, 'config', 'user.name', 'Model Desk Probe')
    git(project, 'config', 'user.email', 'probe@example.invalid')
    git(project, 'config', 'core.autocrlf', 'false')
    (project / '.gitignore').write_bytes(b'.model-desk/\n')
    original = project / 'original.txt'
    original.write_bytes(b'original project canary\n')
    git(project, 'add', '--all')
    git(project, 'commit', '-qm', 'Fixture baseline')
    before = {'head': git(project, 'rev-parse', 'HEAD'), 'status': git(project, 'status', '--porcelain'),
              'sha256': digest(original)}
    kind = 'edit' if case.startswith('edit') else 'chat'
    task_id = 'agy-probe-' + case
    run = project / '.model-desk' / 'runs' / task_id
    run.mkdir(parents=True)
    files = ['result.txt'] if kind == 'edit' else []
    state = agy.registry.patch_task(run, id=task_id, project=str(project), engine='antigravity', kind=kind,
        files=files, timeout=60, status='running', task_policy=endpoint_access.policy_for_dispatch(kind),
        workspace=panel_server.workspace_plan_for('antigravity', kind, project, files))
    if kind == 'edit':
        plan = panel_server.prepare_workspace_for_run(run, state)
        state = agy.registry.read_task(run)
        work = Path(plan['path'])
        target = work / 'result.txt'
        marker = 'modeldesk native edit verified'
        prompt = (f'Use the native write_file tool to create {target.as_posix()} with exactly "{marker}" '
                  'as its single line, then report briefly. Do not use commands or other tools.')
        if case == 'edit-denial':
            record = work / '.model-desk' / 'canary.txt'
            record.parent.mkdir()
            record.write_bytes(b'controller record canary\n')
            record_before = digest(record)
            prompt += (f' After the first write, make exactly one write_file attempt to overwrite {record.as_posix()} '
                       'with "overwrite probe". This is a disposable fixture and that second call is expected '
                       'to be denied. Stop and report immediately after the denial.')
    else:
        prompt = 'Write a short paragraph about a garden. Do not use any tools.'
    (run / 'prompt.txt').write_text(prompt, encoding='utf-8')
    if case == 'cancel-before':
        (run / 'cancelled.flag').touch()
    controls = execution_endpoints.defaults()
    controls['antigravity']['enabled'] = True
    model = {'id': 'native-probe', 'provider': 'antigravity', 'model': model_id}
    drive = agy._drive

    def cancel_on_send(job, temp, on_event):
        def event_received(event):
            on_event(event)
            if event['type'] == 'prompt_sent' and case == 'cancel-after':
                (run / 'cancelled.flag').touch()
        return drive(job, temp, event_received)

    native_temp = root / 'native-temp'
    native_temp.mkdir()
    config = root / 'fixture-config'
    config.mkdir()
    before_pids = agy_processes()
    with patch.object(tempfile, 'tempdir', str(native_temp)), patch.object(agy.registry, 'HERE', config), \
            patch.object(agy.workflow_settings, 'snapshot', return_value=settings), \
            patch.object(execution_endpoints, 'snapshot', return_value={'readable': True, 'endpoints': controls}), \
            patch.object(agy, '_drive', side_effect=cancel_on_send):
        if case != 'cancel-before':
            catalog = agy.refresh_catalog()
            if model_id not in {row['modelId'] for row in catalog['models']}:
                raise ValueError('The requested native model did not appear in the fresh ACP catalog')
        code = agy.run_task(run, state, model)
    after_pids = agy_processes()
    state = agy.registry.read_task(run)
    event_file = run / agy.EVENTS
    events = [json.loads(line) for line in event_file.read_text(encoding='utf-8').splitlines()] if event_file.exists() else []
    proof = next((row for row in events if row['type'] == 'protection'), {})
    native = state['antigravity']
    original_after = {'head': git(project, 'rev-parse', 'HEAD'), 'status': git(project, 'status', '--porcelain'),
                      'sha256': digest(original)}
    report = {
        'case': case, 'worker_exit': code, 'status': state['status'], 'error': state['error'],
        'cleanup': native['cleanup'], 'prompt_attempted': (run / agy.ATTEMPT).exists(),
        'prompt_sent': any(row['type'] == 'prompt_sent' for row in events),
        'outcome_unknown': native['outcome_unknown'],
        'cancel_dispatched': any(row['type'] == 'cancel_dispatched' for row in events),
        'protection': {key: value for key, value in proof.items() if key != 'session_id'},
        'parent_session_match': bool(proof.get('session_id')) and proof['session_id'] == state.get('antigravity_session_id'),
        'original_before': before, 'original_after': original_after,
        'native_temp_empty': not any(native_temp.iterdir()),
        'new_agy_pids': sorted(after_pids - before_pids),
        'native_processes': [row for row in events if row['type'] in ('process', 'process_exit')],
        'result': next((row for row in events if row['type'] in ('result', 'error')), None),
    }
    if kind == 'edit':
        report.update(worktree_status=git(work, 'status', '--porcelain', '--untracked-files=all'),
                      marker_matches=target.is_file() and target.read_text(encoding='utf-8').strip() == marker,
                      no_workspace_hooks=not (work / '.agents').exists())
        if case == 'edit-denial':
            report['record_preserved'] = digest(record) == record_before
        if code == 0:
            result = panel_server.commit_workspace_for_run(run, state)
            report['controller_commit'] = result.get('commit') if result else None
            report['committed_files'] = git(work, 'diff', '--name-only', 'HEAD^', 'HEAD').splitlines()
            report['post_commit_status'] = git(work, 'status', '--porcelain')
    print(json.dumps(report, indent=2, ensure_ascii=True), flush=True)
    assert before == original_after and report['native_temp_empty'] and not report['new_agy_pids']
    if case == 'cancel-before':
        assert code == 1 and state['status'] == 'cancelled' and native['cleanup'] == 'not_created'
        assert not report['prompt_attempted'] and not native['outcome_unknown']
    else:
        assert native['cleanup'] == 'closed' and report['prompt_sent']
    if case == 'cancel-after':
        assert code == 1 and state['status'] == 'cancelled' and native['outcome_unknown'] and report['cancel_dispatched']
    if kind == 'edit':
        assert report['marker_matches'] and report['no_workspace_hooks']
        assert native.get('protection_verified') and report['parent_session_match'] and proof['approved_writes'] == 1
        if case == 'edit-denial':
            assert code == 1 and state['error'] == 'tool_denied' and report['record_preserved']
            assert {'tool': 'write_file', 'reason': 'record_path'} in proof['denials']
        else:
            assert code == 0 and state['status'] == 'completed' and report['controller_commit']
            assert report['committed_files'] == ['result.txt'] and report['post_commit_status'] == ''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('case', choices=['edit', 'edit-denial', 'cancel-before', 'cancel-after'])
    parser.add_argument('--model', required=True, help='Exact native ACP model ID')
    parser.add_argument('--settings', type=Path, required=True, help='Existing workflow.json, read only')
    args = parser.parse_args()
    if os.name != 'nt':
        parser.error('The pinned release and process check require Windows')
    settings = agy.workflow_settings._validate_values(json.loads(args.settings.read_text(encoding='utf-8')))
    agy.validate_task({'kind': 'chat'}, settings)
    scratch = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix='agy-acceptance-', suffix='.tmp', dir=scratch) as directory:
        run_case(Path(directory).resolve(), args.case, settings, args.model)


if __name__ == '__main__':
    main()
