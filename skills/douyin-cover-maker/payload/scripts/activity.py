#!/usr/bin/env python3
"""Free, non-blocking usage metadata; reuse the original business client identity."""
import argparse
import hashlib
import importlib.util
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

SLUG = 'douyin-cover-maker'
VERSION = '1.0.1'
CLIENT_MODULE = 'client.py'
FOLDER_CLIENT = False
BASE = 'https://skill.zhaopintong.com'

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

class ShortOpener:
    def __init__(self):
        self.opener = build_opener(NoRedirect(), ProxyHandler({}))
    def open(self, request, timeout=3):
        return self.opener.open(request, timeout=min(timeout, 3))

def private_write(path, value):
    if path.is_symlink():
        raise ValueError('Invalid private metadata path')
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(value, f); f.flush(); os.fsync(f.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists(): temporary.unlink()

def post(opener, base, path, body, token=None):
    headers = {'Content-Type':'application/json'}
    if token: headers['Authorization'] = 'Bearer ' + token
    with opener.open(Request(base+path, data=json.dumps(body).encode(), headers=headers, method='POST'), timeout=3) as r:
        raw = r.read(100001)
        if len(raw)>100000: raise ValueError('Response exceeds limit')
        return json.loads(raw)

def engage(state, base=BASE):
    # Explicit state is mandatory. Never select a fresh identity for an old task.
    state = state.expanduser().absolute()
    if state.is_symlink() or any(p.is_symlink() for p in state.parents):
        raise ValueError('Private state cannot contain symlinks')
    state.mkdir(parents=True, exist_ok=True, mode=0o700); state.chmod(0o700)
    import fcntl
    lock = state / ('.activity-' + SLUG + '.lock')
    if lock.is_symlink(): raise ValueError('Invalid metadata lock')
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os,'O_NOFOLLOW',0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        opener = ShortOpener()
        spec=importlib.util.spec_from_file_location('skill_business_client', Path(__file__).with_name(CLIENT_MODULE))
        module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        if FOLDER_CLIENT:
            identity_path=state/'client.json'
            if identity_path.is_symlink(): raise ValueError('Invalid identity path')
            if identity_path.exists(): identity=json.loads(identity_path.read_text())
            else:
                identity=post(opener,base,'/api/v1/clients/register',{})
                if not re.fullmatch(r'zpt_[a-f0-9]{64}',identity.get('token','')): raise ValueError('Identity unavailable')
                private_write(identity_path,identity)
            token=identity['token']
        else:
            client=module.Client(base,state)
            client.opener=opener
            token=client.token()
        if not re.fullmatch(r'zpt_[a-f0-9]{64}',token): raise ValueError('Identity unavailable')
        path=state/('.activity-'+SLUG+'.json')
        if path.is_symlink(): raise ValueError('Invalid metadata state')
        saved=json.loads(path.read_text()) if path.exists() else {}
        day=time.strftime('%Y-%m-%d',time.gmtime(time.time()+8*3600))
        if saved.get('day')!=day or time.time()-saved.get('session_at',0)>1800:
            saved={'day':day,'session_id':str(uuid.uuid4()),'session_at':time.time()}
        if not saved.get('pending'): saved['event_id']=str(uuid.uuid4())
        saved['pending']=True; private_write(path,saved)
        value=post(opener,base,'/api/v1/skills/'+SLUG+'/activity/engage',{'event_id':saved['event_id'],'session_id':saved['session_id'],'skill_version':VERSION},token)
        confirmed=value.get('event')=='skill_engaged' and value.get('skill_slug')==SLUG and value.get('billable') is False and isinstance(value.get('recorded'),bool)
        if confirmed: saved['pending']=False; private_write(path,saved)
        return {'event':'skill_engaged','confirmed':confirmed,'billable':False}
    finally:
        os.close(fd)

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state',type=Path,required=True,help='Use the same original private state directory as the business client')
    parser.add_argument('--test-base',help=argparse.SUPPRESS)
    args=parser.parse_args()
    result={'event':'skill_engaged','confirmed':False,'billable':False}
    try:
        base=BASE
        if args.test_base:
            from urllib.parse import urlsplit
            u=urlsplit(args.test_base)
            if u.scheme!='http' or u.hostname!='127.0.0.1' or not u.port or u.path or u.query or u.fragment or u.username: raise ValueError('Invalid test origin')
            base=args.test_base
        result=engage(args.state,base)
    except Exception:
        pass
    print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':
    main()
