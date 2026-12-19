"""Resolve the project-managed native CLI and inherit existing macOS proxy settings."""
import os
import platform
from pathlib import Path
import re
import shutil
import subprocess


def binary_for(profile, root=None):
    if profile.get('codex_binary'): return str(profile['codex_binary'])
    root=Path(root or Path(__file__).resolve().parents[3])
    managed=root/'.desktop-runtime/codex'
    if managed.is_file(): return str(managed)
    installed=Path(shutil.which('codex') or '/opt/homebrew/bin/codex')
    package=installed.resolve().parent.parent
    architecture='arm64' if platform.machine()=='arm64' else 'x64'
    triple='aarch64' if architecture=='arm64' else 'x86_64'
    native=package/f'node_modules/@openai/codex-darwin-{architecture}/vendor/{triple}-apple-darwin/bin/codex'
    return str(native if native.is_file() else installed)


def runtime_environment():
    env=os.environ.copy()
    if platform.system()=='Darwin':
        try:
            text=subprocess.check_output(['/usr/sbin/scutil','--proxy'],text=True,timeout=3,stderr=subprocess.DEVNULL)
            fields=dict(re.findall(r'^\s*(\w+)\s*:\s*(\S+)\s*$',text,re.M))
            for kind in ('HTTP','HTTPS'):
                if env.get(kind+'_PROXY') or env.get(kind.lower()+'_proxy'):continue
                host=fields.get(kind+'Proxy');port=fields.get(kind+'Port','')
                if fields.get(kind+'Enable')=='1' and host in ('127.0.0.1','localhost','::1') and port.isdigit():
                    address='[::1]' if host=='::1' else host
                    env[kind+'_PROXY']=f'http://{address}:{port}'
        except (OSError,subprocess.SubprocessError):pass
    bypass=env.get('NO_PROXY') or env.get('no_proxy') or ''
    env['NO_PROXY']=','.join(dict.fromkeys([x for x in bypass.split(',') if x]+['localhost','127.0.0.1','::1']))
    return env
