"""Colab voice agent: outbound HTTPS only, bounded session, one owned child.

Only reviewed voice paths from the authenticated relay reach fixed loopback.
No browser JavaScript, tunnel, arbitrary host, shell commands from the relay.
"""
import asyncio,json,os,queue,re,secrets,signal,subprocess,sys,tempfile,threading,time
from pathlib import Path
import httpx

class RelayRevoked(RuntimeError):pass
READY='ORPHEUS_RELAY_READY_V1'

async def deliver(network,url,headers,content,*,deadline,clock=time.monotonic,pause=asyncio.sleep):
    """Retry only delivery of the same computed bytes; never re-run synthesis."""
    attempt=0
    while True:
        try:
            response=await network.put(url,headers=headers,content=content)
            if response.status_code in [401,403]:raise RelayRevoked('Colab session revoked or expired')
            if response.status_code in [404,409,410]:return False # cancelled/expired lease
            if response.status_code not in [429,502,503,504]:response.raise_for_status();return True
        except httpx.RequestError:pass
        attempt+=1
        remaining=deadline-clock()
        if remaining<=0:raise RuntimeError('Result delivery deadline exceeded') from None
        await pause(min(remaining,4,attempt))

async def serve(config,on_ready=None,on_transport=None):
    origin=config['origin']
    if origin!='https://ubuntu-a1.tail5dab10.ts.net/voice-relay':raise ValueError('Unexpected relay origin')
    if not re.fullmatch('[a-f0-9]{32}',config['session']) or not re.fullmatch('ov-[a-f0-9]{64}',config['worker']):raise ValueError('Invalid relay session')
    base=origin+'/sessions/'+config['session'];headers={'Authorization':'Bearer '+config['worker']}
    worker=None;tasks=set();completion=None;token='ov-'+secrets.token_hex(32);nonce=config['nonce']
    if not re.fullmatch('[a-f0-9]{64}',nonce):raise ValueError('Invalid setup nonce')
    local_headers={'Authorization':'Bearer '+token}
    started=time.monotonic();deadline=started+min(7200,config.get('max_seconds',7200))
    async with httpx.AsyncClient(timeout=30,trust_env=False) as network,httpx.AsyncClient(timeout=25,trust_env=False) as local:
        try:
            # The setup capability is private to this nonce. Client credentials
            # are saved only after the ready callback's health verification.
            check=await network.get(base+'/take?wait=0',headers=headers);check.raise_for_status()
            if check.json() is not None:raise RuntimeError('Colab session already has queued work')
            if on_transport:await asyncio.to_thread(on_transport)
            print('Colab: authenticated outbound relay reached; loading model.',flush=True)
            env={**os.environ,'ORPHEUS_VOICE_TOKEN':token,'ORPHEUS_SETUP_NONCE':nonce,'PYTHONUNBUFFERED':'1'}
            worker=subprocess.Popen([sys.executable,'-m','setup.colab_runtime'],cwd=config['root'],env=env)
            while True:
                if worker.poll() is not None:raise RuntimeError('Voice model child stopped during startup')
                try:
                    r=await local.get('http://127.0.0.1:8787/v1/health',headers=local_headers,timeout=2)
                    if r.status_code==200 and r.json().get('setup_nonce')==nonce:break
                except httpx.RequestError:pass
                if time.monotonic()-started>600:raise RuntimeError('Model startup deadline exceeded')
                await asyncio.sleep(1)
            print('Ready. Keep this interactive session running while using its voice.',flush=True)
            print(READY,flush=True)
            if on_ready:completion=asyncio.create_task(asyncio.to_thread(on_ready))
            async def handle(job):
                method,path=job['method'],job['path']
                allowed=(method=='GET' and (path=='/v1/health' or re.fullmatch(r'/v1/results/[a-f0-9]{64}(?:\?wait=(?:[0-9]|10))?',path))) or (method=='POST' and path in ['/v1/voices','/v1/warm','/v1/synthesize','/v1/synthesize?wait=8']) or (method=='DELETE' and re.fullmatch('/v1/results/[a-f0-9]{64}',path))
                if not allowed:raise RuntimeError('Relay supplied forbidden operation')
                h=dict(local_headers)
                if job['idem']:h['Idempotency-Key']=job['idem']
                r=await local.request(method,'http://127.0.0.1:8787'+path,headers=h,**({'json':job['body']} if method=='POST' else {}))
                if len(r.content)>3*1024**2:raise RuntimeError('Voice response exceeds relay limit')
                content=r.content
                await deliver(network,base+'/results/'+job['id']+'/'+job['lease']+'?status='+str(r.status_code),headers,content,deadline=time.monotonic()+35)
            failure_since=None
            while time.monotonic()<deadline:
                if completion and completion.done():completion.result();completion=None
                for task in list(tasks):
                    if task.done():tasks.remove(task);task.result()
                if len(tasks)>=4:
                    await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED);continue
                if worker.poll() is not None:raise RuntimeError('Colab voice child ended')
                runtime=await local.get('http://127.0.0.1:8787/v1/runtime',headers=local_headers,timeout=3);runtime.raise_for_status()
                if runtime.json()['idle_seconds']>600 and runtime.json()['pending']==0:break
                try:
                    response=await network.get(base+'/take?wait=5',headers=headers)
                    if response.status_code in [401,403]:raise RelayRevoked('Colab session revoked or expired')
                    if response.status_code in [429,502,503,504]:raise httpx.ConnectError('Transient relay unavailable')
                    response.raise_for_status();failure_since=None
                    job=response.json()
                    if job:tasks.add(asyncio.create_task(handle(job)))
                except httpx.RequestError:
                    failure_since=failure_since or time.monotonic()
                    if time.monotonic()-failure_since>45:raise RuntimeError('Relay unavailable for45 seconds') from None
                    await asyncio.sleep(2)
        except RelayRevoked:
            print('Colab: session ended or was revoked; stopping normally.',flush=True)
        finally:
            if completion:
                # output.eval_js has a35s reader deadline. Do not create a
                # second Colab reply reader while its confirmation is pending.
                try:await asyncio.wait_for(asyncio.shield(completion),36)
                except BaseException:pass
            for task in tasks:task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
            if worker and worker.poll() is None:
                worker.terminate()
                try:worker.wait(timeout=8)
                except subprocess.TimeoutExpired:worker.kill();worker.wait(timeout=5)
            print('Colab stopped: owned voice process and model memory released.',flush=True)

def run(root,pairing,complete,progress=lambda phase:None):
    grant=pairing['relay'];endpoint=grant['endpoint']
    match=re.fullmatch(r'https://ubuntu-a1\.tail5dab10\.ts\.net/voice-relay/sessions/([a-f0-9]{32})',endpoint)
    if not match or grant['session']!=match[1]:raise ValueError('Invalid paired relay endpoint')
    config={'origin':'https://ubuntu-a1.tail5dab10.ts.net/voice-relay','session':grant['session'],'worker':grant['worker_bearer'],'nonce':pairing['nonce'],'root':str(root),'max_seconds':7200}
    process=None
    try:
        progress('tunnel')
        # Jupyter already owns an event loop. The network agent therefore runs
        # outside the kernel, and continues routing health while this main
        # notebook thread waits for the extension's ready confirmation.
        with tempfile.TemporaryDirectory(prefix='.voice-relay-',dir=root) as directory:
            path=Path(directory)/'worker.json';path.write_text(json.dumps(config));path.chmod(0o600)
            process=subprocess.Popen([sys.executable,'-u','-m','setup.colab_relay',str(path)],cwd=root,env={**os.environ,'PYTHONUNBUFFERED':'1'},stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,start_new_session=True)
            confirmed=False;lines=queue.Queue(maxsize=256);deadline=time.monotonic()+7260
            def read_output():
                try:
                    for line in process.stdout:lines.put(line)
                finally:lines.put(None)
            threading.Thread(target=read_output,daemon=True).start()
            try:
                while time.monotonic()<deadline:
                    try:line=lines.get(timeout=1)
                    except queue.Empty:
                        if process.poll() is not None:break
                        continue
                    if line is None:break
                    if line.strip()==READY:
                        if not confirmed:
                            complete(provider='colab',nonce=pairing['nonce'],endpoint=endpoint,bearer=grant['worker_bearer']);confirmed=True
                    else:
                        print(line,end='',flush=True)
                        if line.startswith('Colab: authenticated outbound relay reached;'):progress('model')
                else:raise RuntimeError('Colab session reached its maximum duration.')
            finally:code=stop_group(process)
            if code!=0:raise RuntimeError('Colab voice session ended unexpectedly; inspect the output above.')
    finally:
        try:progress('stopped')
        except Exception:pass

def stop_group(process):
    # Each agent is launched in its own POSIX session. Model children inherit
    # that group, so even a stuck/abrupt agent cannot leave GPU work orphaned.
    try:os.killpg(process.pid,signal.SIGTERM)
    except ProcessLookupError:pass
    try:return process.wait(timeout=12)
    except subprocess.TimeoutExpired:
        try:os.killpg(process.pid,signal.SIGKILL)
        except ProcessLookupError:pass
        return process.wait(timeout=5)

async def cli(config):
    task=asyncio.create_task(serve(config));loop=asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM,task.cancel)
    try:await task
    except asyncio.CancelledError:print('Colab: session stopped.',flush=True)

if __name__=='__main__':
    asyncio.run(cli(json.loads(Path(sys.argv[1]).read_text())))
