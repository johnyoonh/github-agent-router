// Opt-in source-only broker. No GitHub, provider, shell or deployment calls.
const TOKEN = /^[A-Za-z0-9._~-]{32,256}$/;
const ID = /^[A-Za-z0-9_.:/-]{1,160}$/;
const encoder = new TextEncoder();
const shape = (v, keys) => v !== null && typeof v === "object" && !Array.isArray(v)
  && Object.keys(v).sort().join(",") === [...keys].sort().join(",");
const out = (status, body) => Response.json(body, {status, headers: {"Cache-Control":"no-store"}});
const nowSeconds = () => Math.floor(Date.now()/1000);
async function digest(s) { return new Uint8Array(await crypto.subtle.digest("SHA-256",encoder.encode(s))); }
async function same(a,b) {
  const [x,y] = await Promise.all([digest(a),digest(b)]);
  let d=0; for(let i=0;i<x.length;i++) d|=x[i]^y[i]; return d===0;
}
function config(env) {
  const targets=JSON.parse(env.BROKER_TARGET_TOKENS || "{}");
  const repos=JSON.parse(env.BROKER_REPOS || "[]");
  if (!TOKEN.test(env.BROKER_SUBMIT_TOKEN || "") || !Array.isArray(repos) || !repos.length ||
      !repos.every(r=>typeof r==="string" && /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(r)) ||
      !targets || Array.isArray(targets) || typeof targets!=="object") throw Error("configuration");
  const values=Object.values(targets);
  if (!values.length || values.length>20 || Object.keys(targets).some(k=>!ID.test(k)) ||
      values.some(v=>typeof v!=="string" || !TOKEN.test(v) || v===env.BROKER_SUBMIT_TOKEN) ||
      new Set(values).size!==values.length) throw Error("configuration");
  return {targets,repos};
}
async function auth(request, env, cfg) {
  const header=request.headers.get("Authorization") || "";
  if (!header.startsWith("Bearer ")) return null;
  const token=header.slice(7);
  if (!TOKEN.test(token)) return null;
  if (await same(token,env.BROKER_SUBMIT_TOKEN)) return {submit:true};
  for (const [target,secret] of Object.entries(cfg.targets)) if(await same(token,secret)) return {target};
  return null;
}
async function body(request) {
  if (!request.headers.get("content-type")?.toLowerCase().startsWith("application/json") || !request.body) throw Error("body");
  const reader=request.body.getReader(); const chunks=[]; let size=0;
  while(true) {
    const {done,value}=await reader.read(); if(done) break;
    size+=value.byteLength;
    if(size>8192){await reader.cancel();throw Error("body");}
    chunks.push(value);
  }
  const bytes=new Uint8Array(size); let offset=0;
  for(const chunk of chunks){bytes.set(chunk,offset);offset+=chunk.length;}
  return JSON.parse(new TextDecoder("utf-8",{fatal:true}).decode(bytes));
}
function valid(e,cfg,now) {
  if(!shape(e,["payload","signature"]) || typeof e.signature!=="string" || !/^[0-9a-f]{64}$/.test(e.signature)) return false;
  const p=e.payload;
  return shape(p,["version","repository","issue","base_sha","task_class","target","expires_at","job_id","route"]) &&
    p.version===1 && cfg.repos.includes(p.repository) && Object.hasOwn(cfg.targets,p.target) &&
    Number.isSafeInteger(p.issue) && p.issue>0 && typeof p.base_sha==="string" && /^[0-9a-f]{40}$/.test(p.base_sha) &&
    ["audit","implementation","security","device"].includes(p.task_class) &&
    typeof p.job_id==="string" && ID.test(p.job_id) &&
    Number.isSafeInteger(p.expires_at) && p.expires_at>now && p.expires_at<=now+86400 &&
    shape(p.route,["id","agent","model","effort"]) && Object.values(p.route).every(v=>typeof v==="string"&&ID.test(v));
}
function stable(v) {
  if(v!==null&&typeof v==="object"&&!Array.isArray(v))
    return Object.fromEntries(Object.keys(v).sort().map(k=>[k,stable(v[k])]));
  return v;
}
export async function handle(request,env,now=nowSeconds()) {
  if(env.BROKER_ENABLED!=="true") return out(503,{error:"disabled"});
  let cfg,principal;
  try {cfg=config(env);principal=await auth(request,env,cfg);} catch {return out(503,{error:"configuration"});}
  if(!principal) return out(401,{error:"unauthorized"});
  const path=new URL(request.url).pathname;
  try {
    if(request.method==="POST"&&path==="/v1/jobs") {
      if(!principal.submit) return out(403,{error:"forbidden"});
      let e;try{e=await body(request);}catch{return out(400,{error:"invalid request"});}
      if(!valid(e,cfg,now)) return out(400,{error:"invalid job"});
      const p=e.payload, envelope=JSON.stringify(stable(e));
      await env.DB.prepare("INSERT INTO orca_jobs_v1(id,target,envelope,expires_at,created_at,state) VALUES(?,?,?,?,?,'queued') ON CONFLICT(id) DO NOTHING").bind(p.job_id,p.target,envelope,p.expires_at,now).run();
      const row=await env.DB.prepare("SELECT envelope,state FROM orca_jobs_v1 WHERE id=?").bind(p.job_id).first();
      return row?.envelope===envelope?out(200,{job_id:p.job_id,state:row.state}):out(409,{error:"job identity conflict"});
    }
    if(request.method==="POST"&&path==="/v1/claim") {
      if(!principal.target) return out(403,{error:"forbidden"});
      const claim=crypto.randomUUID();
      // Atomic claim. Never requeue an uncertain launch automatically.
      const row=await env.DB.prepare("UPDATE orca_jobs_v1 SET state='claimed',claim_id=?,claimed_at=? WHERE id=(SELECT id FROM orca_jobs_v1 WHERE target=? AND state='queued' AND expires_at>? ORDER BY created_at,id LIMIT 1) AND state='queued' RETURNING envelope,claim_id").bind(claim,now,principal.target,now).first();
      return out(200,row?{envelope:JSON.parse(row.envelope),claim_id:row.claim_id}:{job:null});
    }
    if(request.method==="POST"&&path==="/v1/report") {
      if(!principal.target) return out(403,{error:"forbidden"});
      let r;try{r=await body(request);}catch{return out(400,{error:"invalid request"});}
      if(!shape(r,["job_id","claim_id","state","dispatch_id"]) ||
         typeof r.job_id!=="string" || !ID.test(r.job_id) || typeof r.claim_id!=="string" || !/^[0-9a-f-]{36}$/.test(r.claim_id) ||
         !["launch_reported","blocked"].includes(r.state) ||
         (r.state==="launch_reported" ? typeof r.dispatch_id!=="string" || !/^dispatch_[A-Za-z0-9_-]{1,120}$/.test(r.dispatch_id) : r.dispatch_id!==null))
        return out(400,{error:"invalid report"});
      const row=await env.DB.prepare("UPDATE orca_jobs_v1 SET state=?,reported_at=?,dispatch_id=? WHERE id=? AND target=? AND claim_id=? AND state='claimed' RETURNING id").bind(r.state,now,r.dispatch_id,r.job_id,principal.target,r.claim_id).first();
      if(row) return out(200,{state:r.state});
      const old=await env.DB.prepare("SELECT state,dispatch_id FROM orca_jobs_v1 WHERE id=? AND target=? AND claim_id=?").bind(r.job_id,principal.target,r.claim_id).first();
      return old?.state===r.state && old.dispatch_id===r.dispatch_id?out(200,{state:r.state}):out(409,{error:"report conflict"});
    }
    if(request.method==="POST"&&path==="/v1/status") {
      if(!principal.submit) return out(403,{error:"forbidden"});
      let r;try{r=await body(request);}catch{return out(400,{error:"invalid request"});}
      if(!shape(r,["job_id"])||typeof r.job_id!=="string"||!ID.test(r.job_id))return out(400,{error:"invalid job"});
      const row=await env.DB.prepare("SELECT id,state,expires_at,claimed_at,reported_at,dispatch_id FROM orca_jobs_v1 WHERE id=?").bind(r.job_id).first();
      return row?out(200,{...row,expired:row.expires_at<=now}):out(404,{error:"not found"});
    }
    return out(404,{error:"not found"});
  } catch {return out(503,{error:"state unavailable; reconcile before retry"});}
}
export default {fetch:handle};
