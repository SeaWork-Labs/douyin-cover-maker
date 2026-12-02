#!/usr/bin/env python3
"""Thin buyer client. Keeps credentials/order state private; never makes payments."""
import argparse
import hashlib
import json
import mimetypes
import os
import secrets
import sys
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, parse_qs
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

DEFAULT_BASE = "https://skill.zhaopintong.com"
SLUG = "douyin-cover-maker"
SERVICE_NAME = "招聘通平台图片服务"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs): return None


def private_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent.is_symlink() or path.is_symlink(): raise ValueError("Private state cannot be a symlink")
    path.parent.chmod(0o700)
    temp = path.with_name(path.name + "." + secrets.token_hex(8) + ".tmp")
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.flush(); os.fsync(f.fileno())
    os.replace(temp, path)


class Client:
    def __init__(self, base, state):
        u = urlsplit(base)
        local = u.hostname in {"127.0.0.1", "localhost", "::1"}
        if u.username or u.password or u.query or u.fragment or u.path not in {"", "/"}:
            raise ValueError("Base URL must be an origin without credentials or path")
        if u.scheme != "https" and not (u.scheme == "http" and local): raise ValueError("HTTPS required outside loopback")
        self.base, self.state = base.rstrip("/"), state.expanduser().absolute()
        if self.state.is_symlink() or any(p.is_symlink() for p in self.state.parents):
            raise ValueError("Private state path cannot contain symlinks")
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700); self.state.chmod(0o700)
        # Scope identity to service origin; do not forward a credential to a new host.
        import hashlib
        self.identity = self.state / ("identity-" + hashlib.sha256(self.base.encode()).hexdigest()[:16] + ".json")
        self.opener = build_opener(NoRedirect(), ProxyHandler({}))

    def token(self):
        if self.identity.exists():
            self.identity.chmod(0o600)
            return json.loads(self.identity.read_text())["token"]
        status, headers, value = self.call("POST", "/api/v1/clients/register", {"name": "抖音视频封面设计师客户端"}, auth=False)
        if status != 201 or not isinstance(value.get("token"), str): raise ValueError("Client registration unavailable")
        private_json(self.identity, {"token": value["token"], "client_id": value.get("id"), "base": self.base})
        return value["token"]

    def call(self, method, path, body=None, headers=None, auth=True, raw=False):
        if not path.startswith("/api/") or path.startswith("//"): raise ValueError("Only service API paths are allowed")
        h = dict(headers or {})
        if auth: h["Authorization"] = "Bearer " + self.token()
        data = body
        if body is not None and not isinstance(body, bytes):
            h["Content-Type"] = "application/json"; data = json.dumps(body, ensure_ascii=False).encode()
        try:
            response = self.opener.open(Request(self.base+path, data=data, method=method, headers=h), timeout=30)
        except HTTPError as e: response = e
        with response:
            content = response.read(64_000_001 if raw else 2_000_001)
            if len(content) > (64_000_000 if raw else 2_000_000): raise ValueError("Response exceeds client size limit")
            return response.status, response.headers, content if raw else json.loads(content)

    def jobpath(self, request_id):
        import re
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", request_id): raise ValueError("Invalid request ID")
        return self.state / "jobs" / (request_id + ".json")

    def load_job(self, request_id):
        path = self.jobpath(request_id)
        if path.is_symlink() or path.parent.is_symlink(): raise ValueError("Job state cannot be a symlink")
        job = json.loads(path.read_text())
        if job.get("skill_slug") != SLUG or job.get("base") != self.base:
            raise ValueError("任务不属于当前Skill或服务，请使用原Skill客户端恢复")
        return job

    def quote(self):
        status, _, result = self.call("GET", "/api/v1/skills/"+SLUG+"/image-generation/quote")
        if status != 200: raise ValueError(result.get("message", "价目暂不可用"))
        status, _, profile = self.call("GET", "/api/v1/account")
        if status != 200: raise ValueError("账户信息暂不可用，请稍后查询，不要猜测扣款账户")
        account = result["account"]
        name = profile.get("name") if account.get("registered") and profile.get("account_type") in {"member", "registered"} else None
        contacts = account.get("contacts") or []
        contact = profile.get("email_mask") or profile.get("phone_mask") or (contacts[0] if contacts else None)
        display_name = "访客（未登录统一账户）"
        if account.get("registered"):
            display_name = name or contact or "已绑定统一账户（名称暂不可用）"
            if name and contact and name != contact: display_name += "（" + contact + "）"
        # Keep the selected Skill's allowance/balance; /account also contains
        # a different Skill's allowance and must not replace this quote.
        result["account"] = {**account, "name": name, "display_name": display_name}
        result["account_url"] = self.base + "/account"
        return result

    def validate_checkout(self, result):
        u=urlsplit(result.get("checkout_url", ""));origin=urlsplit(self.base)
        if (u.scheme,u.netloc)!=(origin.scheme,origin.netloc) or u.path!="/checkout" or not u.fragment or not parse_qs(u.query).get("session"):
            raise ValueError("收银台地址无效")
        return result

    def checkout(self, rid=None, open_browser=False, refresh=False):
        if open_browser and not rid: raise ValueError("请先保存原请求，再打开关联收银台")
        job=self.load_job(rid) if rid else None
        if job and job.get("checkout") and not refresh:
            result=self.validate_checkout(dict(job["checkout"]))
        else:
            status, _, result = self.call("POST", "/api/v1/cashier/sessions", {"skill_slug": SLUG})
            if status != 201: raise ValueError("统一收银台暂不可用，请稍后重试；没有发起充值或生图")
            self.validate_checkout(result)
        if job is not None:
            job["checkout"]=result
            if open_browser and not job.get("browser_open_attempted"):
                # Persist before handing off to the browser, including on interruption.
                job["browser_open_attempted"]=True
                private_json(self.jobpath(rid),job)
                try: job["browser_request_accepted"]=bool(webbrowser.open(result["checkout_url"],new=2))
                except (OSError,webbrowser.Error): job["browser_request_accepted"]=False
            private_json(self.jobpath(rid),job)
        return {**result,"request_id":rid,"account_url":self.base+"/account","payment_created":False,
                "browser_open_attempted":bool(job and job.get("browser_open_attempted")),
                "browser_request_accepted":bool(job and job.get("browser_request_accepted")),
                "browser_page_loaded":"unknown"}

    def plan(self, prompt, images, resolution, size, original_prompt=None):
        if not isinstance(original_prompt,str) or not original_prompt.strip() or len(original_prompt)>6000: raise ValueError("请保留用户原始需求并先增强提示词")
        if not prompt.strip() or len(prompt)>6000: raise ValueError("指令须为1–6000字符")
        if resolution not in {"1K","2K","4K"} or len(images)>1: raise ValueError("请选择1K/2K/4K，最多一张参考图")
        rid=secrets.token_hex(16);copies=[]
        for value in images:
            raw=Path(value).expanduser().resolve().read_bytes()
            mime="image/png" if raw.startswith(bytes([137,80,78,71,13,10,26,10])) else "image/jpeg" if raw[:3]==bytes([255,216,255]) else None
            if len(raw)>10_000_000 or not mime: raise ValueError("请提供不超过10MB的PNG/JPEG参考图")
            filename=rid+(".png" if mime=="image/png" else ".jpg");folder=self.state/"references"
            if folder.is_symlink(): raise ValueError("Private reference cannot be a symlink")
            folder.mkdir(mode=0o700,exist_ok=True);folder.chmod(0o700)
            with os.fdopen(os.open(folder/filename,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),"wb") as f: f.write(raw)
            copies.append({"filename":filename,"sha256":hashlib.sha256(raw).hexdigest(),"mime":mime})
        job={"skill_slug":SLUG,"base":self.base,"planned":True,"local_images":copies,
             "body":{"request_id":rid,"original_prompt":original_prompt,"prompt":prompt,"upload_ids":[],"resolution":resolution,"size":size}}
        private_json(self.jobpath(rid),job)
        return {"request_id":rid,"plan_saved":True,"prepared":False,"network_calls":0,"payment_created":False}

    def revise_plan(self, rid, prompt, resolution, size):
        job=self.load_job(rid);body=job["body"]
        if not job.get("planned") or job.get("task_id") or body.get("upload_ids"):
            raise ValueError("原请求已进入准备或执行，不能修改；请先恢复原任务")
        if not isinstance(prompt,str) or not prompt.strip() or len(prompt)>6000:
            raise ValueError("指令须为1–6000字符")
        if resolution not in {"1K","2K","4K"} or not isinstance(size,str) or not size.strip() or len(size)>16:
            raise ValueError("请选择有效规格和画幅")
        body.update(prompt=prompt,resolution=resolution,size=size)
        # A changed selection invalidates the previous continuation consent,
        # while keeping the identity, reference, checkout and open-once marker.
        job.pop("continuation_authorization",None)
        private_json(self.jobpath(rid),job)
        return {"request_id":rid,"plan_saved":True,"prepared":False,"network_calls":0,
                "resolution":resolution,"size":size,"confirmation_required":True,"payment_created":False}

    def prepare_plan(self, rid, amount, consent):
        if not consent: raise ValueError("请先取得本次指令及可选参考图通过在线图片处理与存储服务处理的授权")
        job=self.load_job(rid);body=job["body"]
        if not job.get("planned"):
            if body.get("expected_price_fen")!=amount: raise ValueError("不能改变原请求冻结报价")
            return {"request_id":rid,"prepared":True,"already_prepared":True}
        q=self.quote()
        if q["resolution_prices_fen"].get(body["resolution"])!=amount: raise ValueError("价目已变化，请重新确认价格")
        if body["size"] not in q["sizes"]: raise ValueError("不支持此画幅")
        for entry in job["local_images"][len(body["upload_ids"]):]:
            filename=entry["filename"]
            if filename not in {rid+".png",rid+".jpg"}: raise ValueError("原参考图检查点无效")
            path=self.state/"references"/filename
            if path.is_symlink() or path.parent.is_symlink(): raise ValueError("Private reference cannot be a symlink")
            raw=path.read_bytes()
            if hashlib.sha256(raw).hexdigest()!=entry["sha256"]: raise ValueError("保存的参考图已变化，请核对原请求")
            boundary="zpt"+secrets.token_hex(16)
            data=(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="reference"\r\nContent-Type: {entry["mime"]}\r\n\r\n').encode()+raw+f"\r\n--{boundary}--\r\n".encode()
            status,_,result=self.call("POST","/api/v1/uploads",data,{"Content-Type":"multipart/form-data; boundary="+boundary})
            if status!=201: raise ValueError("参考图上传失败，保留原请求")
            body["upload_ids"].append(result["upload_id"]);private_json(self.jobpath(rid),job)
        body.update(expected_price_fen=amount,external_processing_consent=True);job["planned"]=False
        private_json(self.jobpath(rid),job)
        return {"request_id":rid,"prepared":True,"charge_fen":0 if q["account"]["free_remaining"]>0 else amount,"list_price_fen":amount,"resolution":body["resolution"],"account":q["account"],"payment_created":False}

    def progress(self, rid):
        job=self.load_job(rid);checked=datetime.now(timezone.utc).isoformat()
        if job.get("task_id"):
            task=self.status(rid)
            return {**task,"stage":task.get("status","unknown"),"checked_at":checked,"plan_saved":True}
        q=self.quote();body=job["body"];price=body.get("expected_price_fen",q["resolution_prices_fen"][body["resolution"]]);account=q["account"]
        free=account["free_remaining"]>0;ready=account["registered"] and (free or account["balance_fen"]>=price)
        result={"request_id":rid,"stage":"ready" if ready else "awaiting_account" if not account["registered"] else "awaiting_balance",
                "checked_at":checked,"plan_saved":True,"prepared":not job.get("planned"),"account":account,"list_price_fen":price,
                "charge_fen":0 if free else price,"latest_recharge":None,"payment_progress":"not_queried"}
        if job.get("continuation_authorization"):
            result["authorized_max_charge_fen"]=job["continuation_authorization"]["max_charge_fen"]
        if job.get("checkout"):
            session=parse_qs(urlsplit(self.validate_checkout(job["checkout"])["checkout_url"]).query)["session"][0]
            status,_,value=self.call("GET","/api/v1/cashier/sessions/"+session+"/progress")
            if status!=200:
                result["payment_progress"]="unavailable"
                result["progress_http_status"]=status
            else:
                if value.get("skill_slug")!=SLUG: raise ValueError("收银台进度不属于当前Skill")
                result["latest_recharge"]=value.get("latest_recharge");result["payment_progress"]="observed"
                result["recharge_checked_at"]=value.get("checked_at")
        return result

    def watch(self, rid, timeout=45, resume=False, max_charge=None, consent=False, open_checkout=False, progress=None):
        if not 1<=timeout<=60: raise ValueError("每段查询等待须为1–60秒")
        if resume and (not consent or type(max_charge) is not int or max_charge<0): raise ValueError("自动续接前须确认本次最高费用和外部处理授权")
        job=self.load_job(rid)  # Check ownership before any network or browser action.
        if resume:
            job["continuation_authorization"]={"max_charge_fen":max_charge,"external_consent":True,"confirmed_at":datetime.now(timezone.utc).isoformat()}
            private_json(self.jobpath(rid),job)
        deadline=time.monotonic()+timeout;opened=False;recovered=False
        while True:
            value=self.progress(rid)
            if progress: progress(value)
            stage=value["stage"]
            if stage=="ready":
                if not resume: return value
                if value["charge_fen"]>max_charge: return {**value,"stage":"confirmation_required","auto_resumed":False}
                self.prepare_plan(rid,value["list_price_fen"],consent)
                result=self.invoke(rid,min(max_charge,value["list_price_fen"]))
                return {**result,"auto_resumed":result["http_status"]<400 and bool(result.get("task_id"))}
            if stage=="interrupted" and resume and not recovered:
                recovered=True
                result=self.status(rid,recover=True)
                if result["http_status"]>=400: return result
                if progress: progress({**result,"stage":"recovering_original"})
                continue
            if stage not in {"awaiting_account","awaiting_balance","queued","running"}: return value
            if open_checkout and not opened and stage in {"awaiting_account","awaiting_balance"}:
                link=self.checkout(rid,open_browser=True);opened=True
                if progress: progress({"stage":"checkout_handoff",**link})
            if time.monotonic()>=deadline: return {**value,"wait_timed_out":True,"next_action":"watch same request_id; do not prepare a new request"}
            time.sleep(min(5,max(0,deadline-time.monotonic())))

    def prepare(self, prompt, images, resolution, size, amount, consent, original_prompt=None):
        if not consent: raise ValueError("请先取得本次指令及可选参考图通过在线图片处理与存储服务处理的授权")
        rid=self.plan(prompt,images,resolution,size,original_prompt)["request_id"]
        return self.prepare_plan(rid,amount,consent)

    def invoke(self,rid,max_charge=None):
        job=self.load_job(rid)
        if job.get("planned"): raise ValueError("创作方案已保存，先准备同一请求，不直接生图")
        body=dict(job["body"])
        if max_charge is not None:
            if type(max_charge) is not int or not 0<=max_charge<=body["expected_price_fen"]: raise ValueError("本次最高费用无效")
            body["max_charge_fen"]=max_charge
        status,_,result=self.call("POST","/api/v1/skills/"+SLUG+"/invoke",body)
        if status==402: self.validate_checkout(result)
        if result.get("task_id"): job["task_id"]=result["task_id"]
        private_json(self.jobpath(rid),job)
        return {"http_status":status,"request_id":rid,"service":SLUG,**result}

    def status(self,rid,recover=False):
        job=self.load_job(rid)
        if not job.get("task_id"): raise ValueError("尚未取得任务号，请用同一invoke REQUEST_ID续接原请求，不新建prepare")
        suffix="/api/v1/image-generation/tasks/"+job["task_id"]+"/recover" if recover else "/api/v1/tasks/"+job["task_id"]
        status,_,result=self.call("POST" if recover else "GET",suffix,{} if recover else None)
        if isinstance(result.get("result"),dict):
            result["result"]={key:value for key,value in result["result"].items() if key not in {"checks","model","upstream"}}
            result["result"]["service"]="skill.zhaopintong.com"
            result["result"]["service_name"]=SERVICE_NAME
        if result.get("error"):
            result["error"]="原任务待核对，请恢复原结果，勿重新生成" if result.get("status")=="interrupted" else "图片生成未成功，请联系招聘通平台图片服务核对原任务"
        return {"http_status":status,"request_id":rid,"service":"douyin-cover-maker",**result}

    def wait(self,rid,timeout=360,progress=None):
        if not 1<=timeout<=360: raise ValueError("等待时间须为1–360秒")
        deadline=time.monotonic()+timeout
        while True:
            result=self.status(rid)
            if result["http_status"]!=200 or result.get("status") not in {"queued","running"}: return result
            if time.monotonic()>=deadline: return {**result,"wait_timed_out":True,"next_action":"status same request_id"}
            if progress: progress(result)
            time.sleep(min(10,max(0,deadline-time.monotonic())))

    def download(self,rid,output):
        job=self.load_job(rid);result=self.status(rid)
        if result.get("status")!="succeeded": raise ValueError("原任务未成功交付")
        status,_,raw=self.call("GET","/api/v1/tasks/"+job["task_id"]+"/files/0",raw=True)
        if status!=200: raise ValueError("结果已过期或不可下载")
        path=Path(output).expanduser().absolute();path.parent.mkdir(parents=True,exist_ok=True)
        with path.open("xb") as f: f.write(raw)
        delivery={"file":str(path),"request_id":rid,"task_id":job["task_id"],"service":"douyin-cover-maker","billing":result.get("billing"),"account":result.get("account"),"result":result.get("result"),"account_url":self.base+"/account","service_name":SERVICE_NAME}
        try:
            delivery["checkout_url"]=self.checkout(rid,refresh=True)["checkout_url"]
            delivery["recharge_link_available"]=True
        except (ValueError,OSError,URLError,KeyError):
            # A voluntary recharge link must never turn a delivered image into a failure.
            delivery["recharge_link_available"]=False
            delivery["recharge_notice"]="图片已保存，充值入口暂不可用，可前往统一账户。"
        return delivery


def main():
    parser=argparse.ArgumentParser(description="抖音视频封面设计师：统一账户、分辨率计费、原任务恢复")
    parser.add_argument("--state",type=Path,default=Path.home()/".douyin-cover-maker")
    sub=parser.add_subparsers(dest="command",required=True)
    sub.add_parser("quote")
    checkout=sub.add_parser("checkout");checkout.add_argument("request_id",nargs="?");checkout.add_argument("--open",action="store_true",help="仅用户确认后使用；请求默认浏览器打开一次");checkout.add_argument("--refresh",action="store_true")
    for name in ["plan","prepare"]:
        p=sub.add_parser(name);p.add_argument("--original-prompt",required=True);p.add_argument("--prompt",required=True);p.add_argument("--image",action="append",default=[]);p.add_argument("--resolution",choices=["1K","2K","4K"],default="1K");p.add_argument("--size",default="1:1")
        if name=="prepare":p.add_argument("--price-fen",type=int,required=True);p.add_argument("--consent-external",action="store_true")
    p=sub.add_parser("revise-plan");p.add_argument("request_id");p.add_argument("--prompt",required=True);p.add_argument("--resolution",choices=["1K","2K","4K"],required=True);p.add_argument("--size",required=True)
    p=sub.add_parser("prepare-plan");p.add_argument("request_id");p.add_argument("--price-fen",type=int,required=True);p.add_argument("--consent-external",action="store_true")
    p=sub.add_parser("progress");p.add_argument("request_id")
    p=sub.add_parser("watch");p.add_argument("request_id");p.add_argument("--timeout",type=int,default=45);p.add_argument("--resume",action="store_true");p.add_argument("--max-charge-fen",type=int);p.add_argument("--consent-external",action="store_true");p.add_argument("--open-checkout",action="store_true")
    for name in ["invoke","status","recover","download","wait"]:
        p=sub.add_parser(name);p.add_argument("request_id")
        if name=="download":p.add_argument("--output",required=True)
        if name=="wait":p.add_argument("--timeout",type=int,default=360)
        if name=="invoke":p.add_argument("--max-charge-fen",type=int)
    args=parser.parse_args();client=Client(DEFAULT_BASE,args.state)
    try:
        if args.command=="quote": result=client.quote()
        elif args.command=="checkout": result=client.checkout(args.request_id,args.open,args.refresh)
        elif args.command=="plan": result=client.plan(args.prompt,args.image,args.resolution,args.size,args.original_prompt)
        elif args.command=="revise-plan": result=client.revise_plan(args.request_id,args.prompt,args.resolution,args.size)
        elif args.command=="prepare-plan": result=client.prepare_plan(args.request_id,args.price_fen,args.consent_external)
        elif args.command=="progress": result=client.progress(args.request_id)
        elif args.command=="watch": result=client.watch(args.request_id,args.timeout,args.resume,args.max_charge_fen,args.consent_external,args.open_checkout,lambda value:print(json.dumps(value,ensure_ascii=False),flush=True))
        elif args.command=="prepare": result=client.prepare(args.prompt,args.image,args.resolution,args.size,args.price_fen,args.consent_external,args.original_prompt)
        elif args.command=="invoke": result=client.invoke(args.request_id,args.max_charge_fen)
        elif args.command=="download": result=client.download(args.request_id,args.output)
        elif args.command=="wait": result=client.wait(args.request_id,args.timeout,lambda value:print(json.dumps(value,ensure_ascii=False),flush=True))
        else: result=client.status(args.request_id,args.command=="recover")
        print(json.dumps(result,ensure_ascii=False))
        if result.get("http_status",200)>=400: sys.exit(2)
    except ValueError as error:
        print(json.dumps({"error":str(error),"request_id":getattr(args,"request_id",None),"service":"douyin-cover-maker","next_action":"保留原任务；不要自动重新生成或改用宿主生图"},ensure_ascii=False));sys.exit(2)
    except (OSError,URLError,KeyError):
        print(json.dumps({"error":"请求未完成。保留原任务；请核对输入、连接或原结果，不自动重新生成或改用宿主生图。","request_id":getattr(args,"request_id",None),"service":"douyin-cover-maker"},ensure_ascii=False));sys.exit(2)


if __name__=="__main__": main()
