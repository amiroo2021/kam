"""An optional root-controlled loopback Telegram Bot API for credential-free offline gateway rehearsals. No request-supplied URL, external endpoint, credential, write permission or authority change."""
import json
from release_payload import trusted,need

def initial_config(profile):
    f=profile/'telegram-loopback.json'
    if not f.exists():return '{}\n'
    trusted(f);st=f.stat();need(f.is_file() and st.st_nlink==1 and st.st_mode&0o777==0o600 and st.st_size<256,'unsafe Telegram offline endpoint descriptor');d=json.loads(f.read_bytes());need(isinstance(d,dict) and set(d)=={'port'} and type(d['port']) is int and 1024<=d['port']<=65535,'invalid local Bot API port');base='http://127.0.0.1:'+str(d['port']);return json.dumps({'platforms':{'telegram':{'extra':{'base_url':base+'/bot','base_file_url':base+'/file/bot'}}}})+'\n'
