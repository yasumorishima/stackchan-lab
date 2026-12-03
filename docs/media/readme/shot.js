const {chromium}=require('playwright');const fs=require('fs');const D=__dirname;
(async()=>{const b=await chromium.launch();
const pg=await b.newPage({deviceScaleFactor:2,viewport:{width:960,height:800}});
await pg.goto('file://'+D+'/fig.html');await pg.evaluate(()=>document.fonts.ready);await pg.waitForTimeout(1500);
for(const i of ['how','can','wait','song'])await pg.locator('#'+i).screenshot({path:`${D}/${i}.png`});
const p2=await b.newPage({deviceScaleFactor:1,viewport:{width:960,height:800}});
await p2.goto('file://'+D+'/fig.html');await p2.evaluate(()=>document.fonts.ready);await p2.waitForTimeout(1500);
fs.mkdirSync(D+'/fr',{recursive:true});let n=0;
const steps=[[[],'0.0',3],[['m1'],'0.0',10],[['m1','m2'],'1.8',10],[['m1','m2','m3'],'3.0',14],[['m1','m2','m3','m4'],'6.5',30]];
for(const [on,t,reps] of steps){await p2.evaluate(([on,t])=>{document.querySelectorAll('.msg').forEach(m=>m.classList.toggle('on',on.includes(m.id)));document.getElementById('clk').textContent=t+' 秒'},[on,t]);
 for(let r=0;r<reps;r++)await p2.locator('#chatfig').screenshot({path:`${D}/fr/${String(n++).padStart(3,'0')}.png`});}
await b.close();})();
