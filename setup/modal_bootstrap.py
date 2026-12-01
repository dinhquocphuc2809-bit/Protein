"""Run interactively on Colab CPU. No native helper or workspace proxy key needed."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time


def main(root, source_revision, pairing, complete):
    import modal
    nonce=pairing['nonce']
    if pairing['provider'] != 'modal':
        raise RuntimeError('Open Try Modal before running this notebook.')
    env={**os.environ,'TERM':'dumb','NO_COLOR':'1','COLUMNS':'300','PYTHONUNBUFFERED':'1',
         'ORPHEUS_VOICE_TOKEN':'ov-'+secrets.token_hex(32),'ORPHEUS_SETUP_NONCE':nonce}
    # Login remains a deliberate action on modal.com. Do not click consent or
    # copy a workspace account token back to the extension.
    if not env.get('MODAL_TOKEN_ID'):
        probe=subprocess.run([sys.executable,'-m','modal','profile','current'],capture_output=True,env=env,timeout=20)
        if probe.returncode:
            print('Open the Modal login link below and authorize this deployment.',flush=True)
            subprocess.run([sys.executable,'-m','modal','token','new','--expires-in','1h'],check=True,env=env,timeout=600)
    for args,label,timeout in [(['run','setup/modal_app.py'],'Preparing pinned model weights (one time)',1200),
                               (['deploy','setup/modal_app.py'],'Deploying your durable Modal endpoint',600)]:
        print(label,flush=True)
        subprocess.run([sys.executable,'-m','modal',*args],cwd=root,env=env,check=True,timeout=timeout)
    endpoint=modal.Function.from_name(env.get('ORPHEUS_MODAL_APP','orpheus-voice'),'api').get_web_url()
    import requests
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
