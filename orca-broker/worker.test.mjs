import test from "node:test";
import assert from "node:assert/strict";
import {handle} from "./worker.mjs";
const env={BROKER_ENABLED:"true",BROKER_SUBMIT_TOKEN:"a".repeat(40),BROKER_TARGET_TOKENS:JSON.stringify({local:"b".repeat(40)}),BROKER_REPOS:JSON.stringify(["example/repo"]),DB:{prepare(){throw Error("unexpected DB access");}}};
function req(path,token,body) {
  return new Request("https://broker.example"+path,{method:"POST",headers:{Authorization:"Bearer "+token,"content-type":"application/json"},body:JSON.stringify(body)});
}
test("disabled and unauthenticated fail before DB",async()=>{
  assert.equal((await handle(req("/v1/jobs","a".repeat(40),{}),{...env,BROKER_ENABLED:"false"},1000)).status,503);
  assert.equal((await handle(req("/v1/jobs","x".repeat(40),{}),env,1000)).status,401);
});
test("target cannot submit; submitter cannot claim",async()=>{
  assert.equal((await handle(req("/v1/jobs","b".repeat(40),{}),env,1000)).status,403);
  assert.equal((await handle(req("/v1/claim","a".repeat(40),{}),env,1000)).status,403);
});
test("unknown payload or raw command rejected",async()=>{
  assert.equal((await handle(req("/v1/jobs","a".repeat(40),{command:"echo test"}),env,1000)).status,400);
});
