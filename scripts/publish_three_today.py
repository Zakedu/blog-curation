#!/usr/bin/env python3
import os, time, json, sys, re, html
from pathlib import Path
import httpx

ROOT=Path('/path/to/blog-curation')
for line in (ROOT/'.env').read_text(errors='ignore').splitlines():
    s=line.strip()
    if not s or s.startswith('#') or '=' not in s:
        continue
    k,v=s.split('=',1)
    os.environ[k]=v.strip().strip('"').strip("'")

DB=os.environ['CMS_DB_URL'].rstrip('/')
KEY=os.environ['CMS_DB_KEY']
H={'apikey':KEY,'Authorization':'Bearer '+KEY,'Content-Type':'application/json'}
ADMIN_URL=os.getenv('ADMIN_URL','')

TARGETS=[
    {
        'label':'베리타스알파 2028대입 변화',
        'rec_id':'654aef06-1892-4da3-a1ee-bd9d59a528f5',
        'audience':'parent',
        'length':'medium',
    },
    {
        'label':'Chronicle AI 성적 인플레이션',
        'rec_id':'ae463bcf-a6dd-4db1-aa08-37babc09b981',
        'audience':'academy',
        'length':'medium',
    },
    {
        'label':'The Atlantic 게임형 에듀테크',
        'rec_id':'54067584-bfb6-4074-bbfd-2ee248b698b3',
        'audience':'parent',
        'length':'medium',
    },
]

def get_json(client, path, params=None):
    r=client.get(f'{DB}/rest/v1/{path}',headers=H,params=params,timeout=30)
    if r.status_code>=400:
        raise RuntimeError(f'GET {path} {r.status_code}: {r.text[:500]}')
    return r.json()

def post_json(client, path, body, prefer='return=representation'):
    headers={**H,'Prefer':prefer}
    r=client.post(f'{DB}/rest/v1/{path}',headers=headers,json=body,timeout=30)
    if r.status_code>=400:
        raise RuntimeError(f'POST {path} {r.status_code}: {r.text[:500]} body={body}')
    return r.json() if r.text.strip() else []

def poll_jobs(client, job_ids, timeout_sec=1800):
    start=time.time()
    done={}
    while time.time()-start < timeout_sec:
        rows=get_json(client,'curation_jobs',params=[('select','job_id,job_type,status,result,error,created_at,started_at,finished_at,payload'),('job_id',f'in.({",".join(job_ids)})'),('order','created_at.asc')])
        print('JOB_STATUS', json.dumps([{k:r.get(k) for k in ['job_id','job_type','status','error','result']} for r in rows], ensure_ascii=False), flush=True)
        for r in rows:
            if r.get('status') in ('done','error'):
                done[r['job_id']]=r
        if len(done)==len(job_ids):
            return [done[j] for j in job_ids]
        time.sleep(10)
    raise TimeoutError(f'jobs not done after {timeout_sec}s: {job_ids}')

def strip_html(s):
    return re.sub(r'\s+',' ',re.sub(r'<[^>]+>',' ',s or '')).strip()

with httpx.Client(timeout=60) as client:
    # Confirm recs and existing draft/publish state
    print('TARGETS')
    for t in TARGETS:
        rec=get_json(client,'curation_recommendations',params=[('select','rec_id,title,title_ko,source_name,url,status'),('rec_id',f'eq.{t["rec_id"]}'),('limit','1')])
        print(json.dumps(rec[0] if rec else {'missing':t}, ensure_ascii=False), flush=True)

    draft_ids=[]
    draft_jobs=[]
    for t in TARGETS:
        existing=get_json(client,'curation_drafts',params=[('select','draft_id,rec_id,title,status,image_url,og_image_url'),('rec_id',f'eq.{t["rec_id"]}'),('order','created_at.desc'),('limit','1')])
        if existing:
            d=existing[0]
            print(f'EXISTING_DRAFT {t["label"]}: {d["draft_id"]} {d.get("status")} {d.get("title")}', flush=True)
            draft_ids.append(d['draft_id'])
            continue
        body={'job_type':'draft','payload':{'rec_id':t['rec_id'],'engine':'gpt','length':t['length'],'with_images':True,'audience':t['audience']},'status':'pending'}
        row=post_json(client,'curation_jobs',body)[0]
        draft_jobs.append(row['job_id'])
        print(f'ENQUEUED_DRAFT {t["label"]}: {row["job_id"]}', flush=True)

    if draft_jobs:
        results=poll_jobs(client,draft_jobs,timeout_sec=1500)
        for r in results:
            if r['status']=='error':
                raise RuntimeError(f'draft job error {r["job_id"]}: {r.get("error")}')
            did=(r.get('result') or {}).get('draft_id')
            if did:
                draft_ids.append(did)

    print('DRAFT_IDS', draft_ids, flush=True)

    # Wait for image jobs for these drafts if present. Publish worker also yields, but wait explicitly.
    for _ in range(90):
        pending=[]
        for did in draft_ids:
            imgs=get_json(client,'curation_drafts',params=[('select','draft_id,title,image_url,og_image_url,status'),('draft_id',f'eq.{did}'),('limit','1')])
            d=imgs[0] if imgs else {}
            if not (d.get('image_url') or d.get('og_image_url')):
                jobs=get_json(client,'curation_jobs',params=[('select','job_id,status,error,result,payload'),('job_type','eq.og_image'),('payload->>draft_id',f'eq.{did}'),('order','created_at.desc'),('limit','1')])
                pending.append((did,d.get('title'),jobs[0] if jobs else None))
        if not pending:
            break
        print('WAIT_IMAGES', json.dumps(pending, ensure_ascii=False)[:2000], flush=True)
        # if any image job errored, continue anyway only after a few loops? publish can no-image after yield cap, but we prefer images.
        time.sleep(20)
    else:
        print('IMAGE_WAIT_TIMEOUT continuing to publish checks', flush=True)

    # Publish each draft unless already published
    publish_jobs=[]
    for did in draft_ids:
        pubs=get_json(client,'curation_publishes',params=[('select','publish_id,draft_id,cms_post_id,slug'),('draft_id',f'eq.{did}'),('limit','1')])
        if pubs:
            print(f'EXISTING_PUBLISH {did}: {json.dumps(pubs[0], ensure_ascii=False)}', flush=True)
            continue
        body={'job_type':'publish','payload':{'draft_id':did},'status':'pending'}
        row=post_json(client,'curation_jobs',body)[0]
        publish_jobs.append(row['job_id'])
        print(f'ENQUEUED_PUBLISH {did}: {row["job_id"]}', flush=True)
    if publish_jobs:
        results=poll_jobs(client,publish_jobs,timeout_sec=1200)
        for r in results:
            if r['status']=='error':
                raise RuntimeError(f'publish job error {r["job_id"]}: {r.get("error")}')

    # Collect final rows
    out=[]
    for did in draft_ids:
        d=get_json(client,'curation_drafts',params=[('select','draft_id,rec_id,title,excerpt,content_html,status,image_url,og_image_url,slug'),('draft_id',f'eq.{did}'),('limit','1')])[0]
        p=get_json(client,'curation_publishes',params=[('select','publish_id,draft_id,cms_post_id,slug,created_at,published_at'),('draft_id',f'eq.{did}'),('limit','1')])
        out.append({'draft':{k:v for k,v in d.items() if k!='content_html'}, 'chars':len(strip_html(d.get('content_html',''))), 'publish':p[0] if p else None, 'body_snippet':strip_html(d.get('content_html',''))[:160]})
    print('FINAL_JSON')
    print(json.dumps(out, ensure_ascii=False, indent=2))
