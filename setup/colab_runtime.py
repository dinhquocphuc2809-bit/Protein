"""Bounded single-GPU runtime, compatible with the existing VoiceTransport API."""
import asyncio
import concurrent.futures
import os
import time
from collections import OrderedDict
from types import SimpleNamespace as NS

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from gpu.voice_api import create_api
from setup.worker_auth import protect


class LocalRuntime:
    def __init__(self,engine,*,max_results=128,max_result_bytes=64*1024**2):
        self.engine=engine;self.executor=concurrent.futures.ThreadPoolExecutor(max_workers=1,thread_name_prefix='orpheus-voice')
        self.entries={};self.calls=OrderedDict();self.sequence=0;self.active_submissions=0;self.last_speech=time.monotonic()
        self.max_results=max_results;self.max_result_bytes=max_result_bytes
        self.store=NS(get=NS(aio=self.get),put=NS(aio=self.put),pop=NS(aio=self.pop))
        self.worker=NS(warm=NS(spawn=NS(aio=self.warm)),synthesize=NS(spawn=NS(aio=self.synthesize)))
    def prune(self):
        now=time.time()
        for key,value in list(self.entries.items()):
            if now-value['created']>2*3600:self.entries.pop(key,None)
        for key,(future,created)in list(self.calls.items()):
            if future.done()and now-created>900:self.calls.pop(key,None)
        # Keep small idempotency records for this bounded session while audio
        # uses a separate LRU. A full result cache must not block new sentences.
        completed=[];size=0
        for key,(future,_)in self.calls.items():
            if not future.done():continue
            weight=0
            if not future.cancelled()and future.exception()is None:
                value=future.result()
                if isinstance(value,dict):weight=len(value.get('audio',b''))
            size+=weight;completed.append((key,weight))
        for key,weight in completed:
            if len(self.calls)<=self.max_results and size<=self.max_result_bytes:break
            self.calls.pop(key,None);size-=weight
    async def get(self,key,default=None):
        self.prune();value=self.entries.get(key,default);return dict(value)if value is not None else None
    async def put(self,key,value,skip_if_exists=False):
        self.prune()
        if skip_if_exists and key in self.entries:return False
        if key not in self.entries and len(self.entries)>=8192:raise HTTPException(429,'Runtime session request limit reached; start a new session')
        self.entries[key]=dict(value);return True
    async def pop(self,key,default=None):return self.entries.pop(key,default)
    def remember(self,future):
        self.sequence+=1;key='local-'+str(self.sequence);self.calls[key]=(future,time.time());self.prune();return NS(object_id=key)
    async def warm(self):
        future=concurrent.futures.Future();future.set_result({'ready':True});return self.remember(future)
    async def synthesize(self,*args):
        self.last_speech=time.monotonic();return self.remember(self.executor.submit(self.engine.synthesize,*args))
    def call(self,key):
        self.prune()
        if key not in self.calls:raise HTTPException(410,'Runtime result expired')
        self.calls.move_to_end(key)
        future=self.calls[key][0]
        async def get(timeout):
            if future.cancelled():raise HTTPException(410,'Synthesis cancelled')
            return await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(future)),timeout)
        async def cancel():future.cancel()
        return NS(get=NS(aio=get),cancel=NS(aio=cancel))
    @property
    def pending(self):return sum(not f.done()for f,_ in self.calls.values())
    def app(self,token,nonce,revision):
        web=create_api(self.store,lambda:self.worker,self.call,revision)
        @web.middleware('http')
        async def admission(request,call_next):
            if request.url.path=='/v1/synthesize' and request.method=='POST':
                self.prune()
                known=request.headers.get('Idempotency-Key','')in self.entries
                if not known and self.pending+self.active_submissions>=4:
                    return JSONResponse({'detail':'Voice runtime is busy; retry shortly'},429,headers={'Retry-After':'2','Cache-Control':'no-store'})
                self.active_submissions+=1
                try:return await call_next(request)
                finally:self.active_submissions-=1
            return await call_next(request)
        @web.get('/v1/runtime')
        async def runtime():return {'idle_seconds':time.monotonic()-self.last_speech,'pending':self.pending}
        return protect(web,token,nonce,'colab')
    def close(self):
        for future,_ in self.calls.values():future.cancel()
        self.executor.shutdown(wait=True,cancel_futures=True)
        self.calls.clear();self.entries.clear();self.engine=None


def main():
    # This child is the only process importing/loading the model. Terminating it
    # releases CUDA memory, even if a running Torch kernel cannot be interrupted.
    import torch
    if not torch.cuda.is_available():raise RuntimeError('Select a Colab T4 GPU runtime first')
    from huggingface_hub import snapshot_download
    from setup.voice_engine import VoiceEngine,REVISION
    snapshot_download('k2-fsa/OmniVoice',revision=REVISION)
    engine=VoiceEngine();engine.load();runtime=LocalRuntime(engine)
    import uvicorn
    try:uvicorn.run(runtime.app(os.environ['ORPHEUS_VOICE_TOKEN'],os.environ['ORPHEUS_SETUP_NONCE'],REVISION),host='127.0.0.1',port=8787,log_level='warning',access_log=False,limit_concurrency=24)
    finally:runtime.close()


if __name__=='__main__':main()
