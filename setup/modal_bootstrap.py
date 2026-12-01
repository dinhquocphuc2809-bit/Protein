"""Run interactively on Colab CPU. No native helper or workspace proxy key needed."""
import json
import os
from pathlib import Path
import queue
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time


def _safe(text,env):
    for key,value in env.items():
        if value and len(value)>5 and any(word in key for word in ['TOKEN','SECRET','NONCE','JWT']):
            text=text.replace(value,'[redacted]')
    return re.sub(r'\b(?:ak|as|wk|ws|ov)-[A-Za-z0-9_-]{8,}','[redacted]',text)


def _run(args,env,timeout,cwd=None):
    result=subprocess.run([sys.executable,'-m','modal',*args],env=env,cwd=cwd,
                          capture_output=True,text=True,timeout=timeout)
    output=_safe((result.stdout or '')+'\n'+(result.stderr or ''),env).strip()
    if output:print(output[-12000:],flush=True)
    if result.returncode:
        raise RuntimeError('Modal '+args[0]+' failed (exit '+str(result.returncode)+'). See the sanitized output above.')


def _login(env,timeout=600):
    # Colab does not reliably display inherited child-process stdout. Forward
    # the login URL while the CLI is still waiting, rather than hiding it until
    # subprocess.run returns. Authorization itself remains a user action.
    process=subprocess.Popen([sys.executable,'-m','modal','token','new','--expires-in','1h'],env=env,
                             stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,bufsize=1)
    lines=queue.Queue(maxsize=128);stop=threading.Event()
    def read():
        try:
            for line in process.stdout:
                while not stop.is_set():
                    try:lines.put(line,timeout=.2);break
                    except queue.Full:pass
                if stop.is_set():break
        finally:
            while not stop.is_set():
                try:lines.put(None,timeout=.2);break
                except queue.Full:pass
    reader=threading.Thread(target=read,daemon=True);reader.start();deadline=time.monotonic()+timeout
    try:
        while True:
            remaining=deadline-time.monotonic()
            if remaining<=0:raise TimeoutError('Modal login timed out. Open Try Modal to retry.')
            try:line=lines.get(timeout=min(.2,remaining))
            except queue.Empty:continue
            if line is None:break
            print(_safe(line,env),end='',flush=True)
        code=process.wait(timeout=max(.01,deadline-time.monotonic()))
        if code:raise RuntimeError('Modal login failed (exit '+str(code)+'). No deployment was started.')
    finally:
        stop.set()
        if process.poll()is None:process.kill();process.wait(timeout=10)
        reader.join(timeout=1);process.stdout.close()


def _authenticated(env):
    # `profile current` prints "default" and exits 0 on a brand-new runtime
    # with NO credentials. Verify a real authenticated API request instead.
    result=subprocess.run([sys.executable,'-m','modal','token','info'],capture_output=True,text=True,env=env,timeout=30)
    if result.returncode==0:return True
    output=(result.stdout or '')+'\n'+(result.stderr or '')
    if re.search(r'token[^\n]{0,60}(?:missing|invalid|expired)|could not authenticate|unauthenticated|unauthorized|authentication failed',output,re.I):return False
    raise RuntimeError('Unable to verify Modal login. Check the connection and try again. '+_safe(output,env)[-2000:])


def _endpoint(env):
    # The notebook kernel may have imported Modal before subprocess login.
    # Its in-memory config then remains stale. Resolve in a fresh process that
    # reads the credentials just verified above; never copy those credentials.
    code="import os,modal;print('ORPHEUS_ENDPOINT:'+modal.Function.from_name(os.environ.get('ORPHEUS_MODAL_APP','orpheus-voice'),'api').get_web_url())"
    result=subprocess.run([sys.executable,'-c',code],env=env,capture_output=True,text=True,timeout=60)
    values=re.findall(r'^ORPHEUS_ENDPOINT:(https://[a-z0-9][a-z0-9.-]*\.modal\.run)/?$',result.stdout or '',re.M|re.I)
    if result.returncode or len(values)!=1:
        raise RuntimeError('Unable to resolve the deployed Modal endpoint. '+_safe(result.stderr or '',env)[-2000:])
    return values[0]


def main(root, source_revision, pairing, complete,progress=lambda phase:None):
    nonce=pairing['nonce']
    if pairing['provider'] != 'modal':
        raise RuntimeError('Open Try Modal before running this notebook.')
    env={**os.environ,'TERM':'dumb','NO_COLOR':'1','COLUMNS':'300','PYTHONUNBUFFERED':'1',
         'ORPHEUS_VOICE_TOKEN':'ov-'+secrets.token_hex(32),'ORPHEUS_SETUP_NONCE':nonce}
    # Login remains a deliberate action on modal.com. Do not click consent or
    # copy a workspace account token back to the extension.
    if not _authenticated(env):
        if any(env.get(k)for k in ['MODAL_TOKEN_ID','MODAL_TOKEN_SECRET','MODAL_OAUTH_REFRESH_TOKEN','MODAL_OAUTH_CLIENT_ID','MODAL_OAUTH_JWT_KEY']):
            raise RuntimeError('Configured Modal environment credentials are invalid or expired. Update them before retrying; no deployment was started.')
        progress('modal_login')
        print('Open the Modal login link below and authorize this deployment.',flush=True)
        _login(env)
        if not _authenticated(env):raise RuntimeError('Modal login was not verified. No deployment was started.')
    # A named app-scoped secret is safe to reference when prepare/GPU import
    # this module without the web container's authentication environment.
    with tempfile.TemporaryDirectory(prefix='orpheus-auth-')as directory:
        path=Path(directory)/'secret.json'
        path.write_text(json.dumps({k:env[k]for k in ['ORPHEUS_VOICE_TOKEN','ORPHEUS_SETUP_NONCE']}),encoding='utf8')
        _run(['secret','create',env.get('ORPHEUS_MODAL_APP','orpheus-voice')+'-auth','--from-json',str(path),'--force'],env,60)
    for args,label,timeout in [(['run','setup/modal_app.py'],'Preparing pinned model weights (one time)',1200),
                               (['deploy','setup/modal_app.py'],'Deploying your durable Modal endpoint',600)]:
        print(label,flush=True)
        progress('preparing'if args[0]=='run'else'deploying')
        _run(args,env,timeout,cwd=root)
    endpoint=_endpoint(env)
    import requests
    progress('verifying')
    for attempt in range(3):
        try:
            r=requests.get(endpoint+'/v1/health',headers={'Authorization':'Bearer '+env['ORPHEUS_VOICE_TOKEN']},timeout=20)
            r.raise_for_status();health=r.json()
            if health.get('setup_nonce')!=nonce:raise RuntimeError('Deployment verification failed.')
            break
        except Exception:
            if attempt==2:raise
            time.sleep(2)
    complete(provider='modal',nonce=nonce,endpoint=endpoint,bearer=env['ORPHEUS_VOICE_TOKEN'])
    print('Connected. You may stop this CPU notebook. Future sessions reuse the saved Modal endpoint; the GPU scales to zero when idle.',flush=True)


if __name__=='__main__':
    raise SystemExit('Launch the reviewed Orpheus Voice setup notebook.')
