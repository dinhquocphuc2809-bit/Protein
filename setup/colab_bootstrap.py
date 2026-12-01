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

CLOUDFLARED_URL='https://github.com/cloudflare/cloudflared/releases/download/2026.11.2/cloudflared-linux-amd64'
CLOUDFLARED_SHA256='56f13335143ec0e22772963290683a84a04114a35ec64cbc794a4d39ff9bb8cf'


def stop(process):
    if process and process.poll()is None:
        process.terminate()
        try:process.wait(timeout=8)
        except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)


def main(root,source_revision,pairing,complete):
    if pairing['provider']!='colab':raise RuntimeError('Open Try Colab before running this notebook.')
    import requests
    import torch
    if not torch.cuda.is_available():raise RuntimeError('Choose Runtime > Change runtime type > T4 GPU, then run again.')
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
        print('Loading the pinned OmniVoice model on GPU. The first download can take several minutes.',flush=True)
        worker=subprocess.Popen([sys.executable,'-m','setup.colab_runtime'],cwd=root,env=env)
        deadline=time.monotonic()+900
        while True:
            if worker.poll()is not None:raise RuntimeError('Voice runtime stopped before it was ready; inspect the output above.')
            try:
                response=requests.get('http://127.0.0.1:8787/v1/health',headers=headers,timeout=2)
                if response.ok and response.json().get('setup_nonce')==nonce:break
            except requests.RequestException:pass
            if time.monotonic()>deadline:raise RuntimeError('Model startup exceeded 15 minutes')
            time.sleep(2)
        tunnel=subprocess.Popen([str(binary),'tunnel','--url','http://127.0.0.1:8787','--no-autoupdate','--protocol','http2'],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        found=threading.Event();endpoints=[]
        def read_tunnel():
            for line in tunnel.stdout:
                match=re.search(r'https://[a-z0-9-]+\.trycloudflare\.com',line)
                if match and not endpoints:endpoints.append(match.group());found.set()
        threading.Thread(target=read_tunnel,daemon=True).start()
        if not found.wait(timeout=60):raise RuntimeError('Could not create HTTPS tunnel; retry this session.')
        origin=endpoints[0]
        for attempt in range(12):
            try:
                response=requests.get(origin+'/v1/health',headers=headers,timeout=8);response.raise_for_status()
                if response.json().get('setup_nonce')!=nonce:raise RuntimeError('Tunnel belongs to a different runtime')
                break
            except requests.RequestException:
                if attempt==11:raise RuntimeError('Tunnel is not reachable from this runtime')from None
                time.sleep(2)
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


if __name__=='__main__':raise SystemExit('Run the reviewed Orpheus Voice Colab notebook.')
