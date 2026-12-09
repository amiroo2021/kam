"""Exercise the Orders tab's real click handler using canonical account-state rows."""
import subprocess
from pathlib import Path


def test_displayed_order_group_previews_exact_ids_without_widening():
    app = Path(__file__).resolve().parents[1] / 'webtrade2/static/app.js'
    subprocess.run(['node', '-e', r'''
const fs=require('fs'),vm=require('vm'),assert=require('node:assert/strict');
const src=fs.readFileSync(process.argv[1],'utf8');
const seam='  wire();\n  boot();'; assert.ok(src.includes(seam));
const posts=[], alerts=[]; let click;
const box={querySelectorAll:sel=>sel==='[data-ord-action]'?[{dataset:{ordIndex:'0',ordAction:'cancel'},addEventListener:(_,fn)=>{click=fn}}]:[]};
const ctx={console, document:{addEventListener(){}, querySelector:sel=>sel==='#dataPanel'?box:null}, alert:t=>alerts.push(t), fetch:async(path,opt)=>{posts.push([path,JSON.parse(opt.body)]);return {ok:true,json:async()=>({preview_id:'fixture'})}}};
vm.runInNewContext(src.replace(seam,'  globalThis.render=renderBottom;globalThis.state=state;'),ctx);
Object.assign(ctx.state,{exchange:'hyperliquid',account:'paper',bottomTab:'orders'});
async function press(row){ctx.state.accountState={order_groups:[{symbol:'BTC',side:'sell',classification:'entry_limit',...row}]};ctx.render();let stopped=false;await click({stopPropagation(){stopped=true}});assert.ok(stopped)}
(async()=>{
 for (const ids of [['101'],['101','9007199254740993']]) {await press({order_ids:ids,order_count:ids.length});let [url,body]=posts.at(-1)||[];assert.equal(url,'/api/orders/cancel_exact');assert.deepEqual(body.order_ids,ids);}
 for(const row of [{order_count:2,order_ids:['101']},{order_count:1,order_ids:[]},{order_count:2,order_ids:['101','101']},{order_count:1,order_ids:[9007199254740992]},{order_count:1}]) await press(row);
 assert.equal(posts.length,2);assert.equal(alerts.length,5);
})().catch(err=>{console.error(err);process.exitCode=1});
''', str(app)], check=True)
