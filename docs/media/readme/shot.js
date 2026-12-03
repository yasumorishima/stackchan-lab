const {chromium}=require('playwright');const fs=require('fs');const D=__dirname;
(async()=>{const b=await chromium.launch();
const pg=await b.newPage({deviceScaleFactor:2,viewport:{width:960,height:800}});
await pg.goto('file://'+D+'/fig.html');await pg.evaluate(()=>document.fonts.ready);await pg.waitForTimeout(1500);
for(const i of ['how','can','wait','song'])await pg.locator('#'+i).screenshot({path:`${D}/${i}.png`});
await b.close();})();
