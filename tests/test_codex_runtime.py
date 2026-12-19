from advisor.llm.codex_runtime import binary_for,runtime_environment


def test_managed_native_binary_precedes_node_wrapper(tmp_path):
 p=tmp_path/'.desktop-runtime/codex';p.parent.mkdir();p.write_text('native')
 assert binary_for({},tmp_path)==str(p)
 assert binary_for({'codex_binary':'explicit'},tmp_path)=='explicit'


def test_inherits_local_system_proxy_without_overriding_explicit_proxy(monkeypatch):
 for key in ('HTTP_PROXY','HTTPS_PROXY','http_proxy','https_proxy','NO_PROXY','no_proxy'):monkeypatch.delenv(key,raising=False)
 monkeypatch.setattr('advisor.llm.codex_runtime.platform.system',lambda:'Darwin')
 monkeypatch.setattr('advisor.llm.codex_runtime.subprocess.check_output',lambda *a,**kw:'HTTPEnable : 1\nHTTPProxy : 127.0.0.1\nHTTPPort : 6850\nHTTPSEnable : 1\nHTTPSProxy : 127.0.0.1\nHTTPSPort : 6850\n')
 assert runtime_environment()['HTTPS_PROXY']=='http://127.0.0.1:6850'
 monkeypatch.setenv('HTTPS_PROXY','http://localhost:1234')
 assert runtime_environment()['HTTPS_PROXY']=='http://localhost:1234'
 assert '127.0.0.1' in runtime_environment()['NO_PROXY']
