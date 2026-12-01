"""Explicit interactive GPU session with a pinned, authenticated HTTPS tunnel."""
import hashlib
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from collections import deque

CLOUDFLARED_URL='https://github.com/cloudflare/cloudflared/releases/download/2026.11.2/cloudflared-linux-amd64'
CLOUDFLARED_SHA256='56f13335143ec0e22772963290683a84a04114a35ec64cbc794a4d39ff9bb8cf'


def wait_tunnel(origin,headers,nonce,*,timeout=120,session=None,clock=time.monotonic,pause=time.sleep):
    """New quick-tunnel DNS may initially be negatively cached by the runtime.

    Retry health only, never restart the model/tunnel or replay synthesis.
    A wall-clock deadline bounds the whole sequence, including HTTP waits.
    """
    import requests
    session=session or requests
    deadline=clock()+timeout;attempt=0;last='not ready'
    while clock()<deadline:
        attempt+=1
        try:
            response=session.get(origin+'/v1/health',headers=headers,timeout=max(.1,min(8,deadline-clock())))
            response.raise_for_status()
            if response.json().get('setup_nonce')!=nonce:raise RuntimeError('Tunnel belongs to a different runtime')
            return
        except requests.RequestException as error:
            last=type(error).__name__
            # Only the first diagnostic contains detail; no credential headers
            # or body are logged. The URL has no user token/query parameters.
            if attempt==1:print('Waiting for tunnel routing: '+last+' · '+str(error)[:250],flush=True)
        remaining=deadline-clock()
        if remaining>0:pause(min(remaining,min(6,attempt*2)))
    raise RuntimeError('Tunnel health deadline exceeded after '+str(attempt)+' attempts ('+last+'). No GPU/model restart was attempted.')from None


def stop(process):
    if process and process.poll()is None:
        process.terminate()
        try:process.wait(timeout=8)
        except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)


def open_tunnel(binary,*,timeout=120,attempt_timeout=40,factory=subprocess.Popen,clock=time.monotonic,pause=time.sleep):
    """Retry only quick-tunnel creation; no model or synthesis exists here."""
    deadline=clock()+timeout
    for attempt in range(1,4):
        if clock()>=deadline:break
        process=factory([str(binary),'tunnel','--url','http://127.0.0.1:8787','--no-autoupdate','--protocol','http2'],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        found=threading.Event();urls=[];errors=deque(maxlen=4)
        def read_output(proc=process,event=found,results=urls,diagnostics=errors):
            for line in proc.stdout:
                # Quick tunnel hostnames contain hyphens. Never mistake the
                # api.trycloudflare.com management URL for a voice endpoint.
                match=re.search(r'https://[a-z0-9]+-[a-z0-9-]+\.trycloudflare\.com',line)
                if match and not results:results.append(match.group());event.set()
                if re.search(r'\bERR\b|error|failed|timed out',line,re.I):
                    diagnostics.append(re.sub(r'(?i)(token|password|secret)[=: ]+[^ ,]+',r'\1=[redacted]',line.strip())[:200])
        threading.Thread(target=read_output,daemon=True).start()
        attempt_end=min(deadline,clock()+attempt_timeout)
        while not found.is_set()and process.poll()is None and clock()<attempt_end:
            found.wait(min(.25,max(0,attempt_end-clock())))
        if found.is_set()and process.poll()is None:return process,urls[0]
        code=process.poll();stop(process)
        detail=errors[-1]if errors else 'No public tunnel URL was announced'
        print('Tunnel attempt '+str(attempt)+' failed (exit '+str(code)+'): '+detail,flush=True)
        if clock()<deadline and attempt<3:pause(min(deadline-clock(),attempt*2))
    raise RuntimeError('Could not create HTTPS tunnel within its bounded retries. The voice model was not started.')


def main(root,source_revision,pairing,complete,progress=lambda phase:None):
    if pairing['provider']!='colab':raise RuntimeError('Open Try Colab before running this notebook.')
    import requests
    import torch
    if not torch.cuda.is_available():raise RuntimeError('Choose Runtime > Change runtime type > T4 GPU, then run again.')
    if not re.search(r'\bT4\b',torch.cuda.get_device_name(0)):raise RuntimeError('The allocated GPU is not T4; no voice model was loaded.')
    token='ov-'+secrets.token_hex(32);nonce=pairing['nonce']
    env={**os.environ,'ORPHEUS_VOICE_TOKEN':token,'ORPHEUS_SETUP_NONCE':nonce,'PYTHONUNBUFFERED':'1'}
    headers={'Authorization':'Bearer '+token}
    binary=Path(root)/'cloudflared'
    if not binary.exists()or hashlib.sha256(binary.read_bytes()).hexdigest()!=CLOUDFLARED_SHA256:
        response=requests.get(CLOUDFLARED_URL,timeout=60);response.raise_for_status()
        if hashlib.sha256(response.content).hexdigest()!=CLOUDFLARED_SHA256:raise RuntimeError('Tunnel integrity check failed')
        binary.write_bytes(response.content);binary.chmod(0o700)
    worker=tunnel=None
    try:
        print('Creating the authenticated HTTPS route before loading the GPU model.',flush=True)
        progress('tunnel')
        tunnel,origin=open_tunnel(binary)
        print('Loading the pinned OmniVoice model on GPU. The first download can take several minutes.',flush=True)
        progress('model')
        worker=subprocess.Popen([sys.executable,'-m','setup.colab_runtime'],cwd=root,env=env)
        deadline=time.monotonic()+900
        while True:
            if tunnel.poll()is not None:raise RuntimeError('Tunnel ended during model startup; retry the setup cell.')
            if worker.poll()is not None:raise RuntimeError('Voice runtime stopped before it was ready; inspect the output above.')
            try:
                response=requests.get('http://127.0.0.1:8787/v1/health',headers=headers,timeout=2)
                if response.ok and response.json().get('setup_nonce')==nonce:break
            except requests.RequestException:pass
            if time.monotonic()>deadline:raise RuntimeError('Model startup exceeded 15 minutes')
            time.sleep(2)
        wait_tunnel(origin,headers,nonce)
        complete(provider='colab',nonce=nonce,endpoint=origin,bearer=token)
        print('Connected. Keep this cell running while using the voice. Stop the cell to unload the model and close the tunnel. Disconnect/delete the Colab runtime to release its allocated GPU.',flush=True)
        session_end=time.monotonic()+2*3600
        while time.monotonic()<session_end:
            if worker.poll()is not None or tunnel.poll()is not None:raise RuntimeError('Runtime or tunnel ended. Open Try Colab to start a new session.')
            response=requests.get('http://127.0.0.1:8787/v1/runtime',headers=headers,timeout=3);response.raise_for_status()
            if response.json()['idle_seconds']>600 and response.json()['pending']==0:
                print('No voice request for 10 minutes; stopping the model and tunnel.',flush=True);break
            time.sleep(5)
    finally:
        stop(tunnel);stop(worker)
        print('Voice process stopped; its model memory and tunnel were released.',flush=True)
        try:progress('stopped')
        except Exception:pass # Expired/disconnected extension must not block cleanup.


if __name__=='__main__':raise SystemExit('Run the reviewed Orpheus Voice Colab notebook.')
