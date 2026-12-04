"""Explicit interactive notebook <-> installed extension pairing, no URL secrets."""
import json


def exchange(kind, **fields):
    from google.colab import output
    # eval_js runs in a Colab output frame. The isolated content script forwards
    # only after the extension validates the registered top notebook tab/URL.
    payload = json.dumps({'type': kind, **fields}, ensure_ascii=True)
    result=output.eval_js("""new Promise((resolve,reject)=>{
      const request=crypto.randomUUID().replaceAll('-','');
      const timer=setTimeout(()=>{window.removeEventListener('message',receive);reject(Error('Open Try Modal/Try Colab in Orpheus Voice before running this notebook.'));},30000);
      function receive(e){if(e.source!==window||e.origin!==location.origin||e.data?.type!=='orpheusVoiceSetupReply'||e.data.request!==request)return;
        clearTimeout(timer);window.removeEventListener('message',receive);
        if(e.data.error)reject(Error(e.data.error));else resolve(e.data.value);}
      window.addEventListener('message',receive);
      window.postMessage({...""" + payload + """,request},location.origin);
    })""",timeout_sec=35)
    if result is None:raise RuntimeError('Notebook connection confirmation timed out. Open the extension setup tab and try again.')
    return result
