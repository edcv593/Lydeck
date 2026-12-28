const assert = require("node:assert/strict");
const source = require("node:fs").readFileSync(require("node:path").join(__dirname, "../static/updates.js"), "utf8");
const title = {dataset:{}}, note = {textContent:"已接管 · 独立更新"};
const row = {dataset:{name:"demo"}, querySelector:key=>key==="b"?title:note};
const button = {closest:()=>row}, fields = {}, $ = key=>fields[key]??={};
const document = {body:{dataset:{csrf:"test-token"}}, querySelectorAll:()=>[button]};
let fail = false, closed = 0, refreshed = 0;
const refresh = ()=>refreshed++;
$("uc-meta-modal").showModal = ()=>{};
$("uc-meta-modal").close = ()=>closed++;
async function fetch(path, {method, body}) {
  assert.equal(path, "/docker/containers/meta");
  assert.equal(method, "POST");
  assert.deepEqual(body.getAll("csrf"), ["test-token"]);
  assert.equal(body.get("name"), "demo");
  return {ok:!fail, json:async()=>fail?{message:"拒绝保存"}:Object.fromEntries(body)};
}
// Exercise the actual request helper and modal handlers without starting the rest of the dashboard.
eval(source.slice(source.indexOf("async function api("), source.indexOf("const post=")) +
     source.slice(source.indexOf("let ucMetaRow=")));
(async () => {
  const submit = ()=>$("uc-meta-form").onsubmit({preventDefault(){}});
  button.onclick();
  $("uc-meta-alias").value = " 网关 ";
  $("uc-meta-note").value = " 会员服务 ";
  await submit();
  assert.equal(title.dataset.caption, "网关");
  assert.equal(note.textContent, "已接管 · 独立更新 · 会员服务");
  button.onclick();
  $("uc-meta-alias").value = $("uc-meta-note").value = "";
  fail = true;
  await submit();
  assert.equal(closed, 1);
  assert.equal($("uc-meta-msg").textContent, "拒绝保存");
  assert.equal($("uc-meta-save").disabled, false);
  fail = false;
  await submit();
  assert.equal(title.dataset.caption, "");
  assert.equal(note.textContent, "已接管 · 独立更新");
  assert.equal(refreshed, 2);
  assert.equal(closed, 2);
})().catch(error=>{console.error(error);process.exitCode=1;});
