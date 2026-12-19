import json
import os
from pathlib import Path
import sys
import threading
import time

import pytest

from advisor.llm.llm_client import LLMClient, LLMError


def executable(tmp_path, body):
    path = tmp_path / 'fake codex'
    path.write_text('#!' + str(Path(sys.executable).resolve()) + '\n' + body)
    path.chmod(0o700)
    return str(path)


def profile(path):
    return {'provider_type': 'codex_cli', 'api_style': 'codex_cli', 'model': '', 'codex_binary': path}


def test_signed_in_cli_without_key_returns_real_result(tmp_path):
    path = executable(tmp_path, '''import sys,json,pathlib
args=sys.argv[1:]
assert '--ignore-user-config' in args
assert args[args.index('--sandbox')+1]=='read-only'
assert '--ephemeral' in args
assert '$(touch bad)' in sys.stdin.read()
pathlib.Path(args[args.index('-o')+1]).write_text('分析结论')
print(json.dumps({'type':'turn.completed','usage':{'input_tokens':12,'output_tokens':3}}))
''')
    text, usage = LLMClient().complete(profile(path), None, [{'role':'user','content':'$(touch bad)'}])
    assert text == '分析结论'
    assert usage['mode'] == 'real'
    assert usage['total_tokens'] == 15
    assert not (tmp_path / 'bad').exists()


@pytest.mark.parametrize('body', ["raise SystemExit(2)", "", "import sys,pathlib; pathlib.Path(sys.argv[sys.argv.index('-o')+1]).write_text('not json')"])
def test_cli_failure_never_falls_back_to_mock(tmp_path, body):
    with pytest.raises(LLMError):
        LLMClient(retries=0).complete(profile(executable(tmp_path, body)), None, [], response_format='json')


def test_cli_timeout_stops_process(tmp_path):
    path = executable(tmp_path, 'import time; time.sleep(20)')
    start = time.monotonic()
    with pytest.raises(LLMError, match='超时'):
        LLMClient(timeout=1, retries=0).complete(profile(path), None, [])
    assert time.monotonic() - start < 5


def test_json_result_is_validated(tmp_path):
    path = executable(tmp_path, '''import sys,pathlib
pathlib.Path(sys.argv[sys.argv.index('-o')+1]).write_text('{"facts": []}')
''')
    text, usage = LLMClient().complete(profile(path), None, [], response_format='json')
    assert json.loads(text) == {'facts': []}
    assert usage['mode'] == 'real'


def test_cancellation_stops_cli(tmp_path):
    path = executable(tmp_path, 'import time; time.sleep(20)')
    event = threading.Event()
    timer = threading.Timer(0.2, event.set)
    timer.start()
    try:
        with pytest.raises(LLMError, match='取消'):
            LLMClient(retries=0).complete(profile(path), None, [], cancel_event=event)
    finally:
        timer.cancel()


def test_codex_success_and_failure_are_audited(tmp_path):
    from advisor.llm.prompt_logger import PromptLogger
    from advisor.repositories.prompt_log_repository import PromptLogRepository
    from advisor.web.db import ResearchDatabase
    repo = PromptLogRepository(ResearchDatabase(tmp_path / 'audit.sqlite3'))
    client = LLMClient(logger=PromptLogger(repo), retries=0)
    path = executable(tmp_path, "import sys,pathlib; pathlib.Path(sys.argv[sys.argv.index('-o')+1]).write_text('完成')")
    _, usage = client.complete(profile(path), None, [], force_mock=True)
    assert usage['mode'] == 'real'
    assert repo.list_recent(1)[0]['status'] == 'completed'
    executable(tmp_path, 'raise SystemExit(3)')
    with pytest.raises(LLMError):
        client.complete(profile(path), None, [])
    assert repo.list_recent(1)[0]['status'] == 'failed'
    assert repo.list_recent(1)[0]['provider'] == 'codex_cli'


def test_timeout_kills_child_process_group(tmp_path):
    pidfile = tmp_path / 'child.pid'
    path = executable(tmp_path, 'import subprocess,sys,time,pathlib\np = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])\npathlib.Path(' + repr(str(pidfile)) + ').write_text(str(p.pid))\ntime.sleep(30)')
    with pytest.raises(LLMError, match='超时'):
        LLMClient(timeout=1).complete(profile(path), None, [])
    pid = int(pidfile.read_text())
    # On macOS the orphan is reaped by launchd shortly after its group is killed.
    deadline = time.monotonic() + 2
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < deadline, 'Codex child process survived timeout'
        time.sleep(0.05)


def test_codex_profile_detection_supports_provider_and_protocol():
    from advisor.llm import codex_cli
    detect = getattr(codex_cli, 'is_codex_profile', lambda p: False)
    assert detect({'provider_type': 'codex_cli'})
    assert detect({'api_style': 'codex_cli'})
    assert not detect({'provider_type': 'openai', 'api_style': 'openai_chat'})
