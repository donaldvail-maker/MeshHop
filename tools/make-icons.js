// Renders icon PNGs and the README banner from docs/icon.svg.  usage: node render.js ICON_SVG OUT_ROOT [banner]
const { chromium } = require('playwright'); const fs = require('fs'); const path = require('path');
(async () => {
  const [svgPath, out, wantBanner] = process.argv.slice(2);
  const svg = fs.readFileSync(svgPath, 'utf8').replace(/<metadata>[\s\S]*?<\/metadata>/, '');
  const uri = 'data:image/svg+xml;base64,' + Buffer.from(svg).toString('base64');
  const b = await chromium.launch(); const pg = await b.newPage();
  const shot = async (html, w, h, file) => { await pg.setViewportSize({width:w, height:h}); await pg.setContent(html); await pg.evaluate(() => Promise.all([...document.images].map(i => i.decode()))); await pg.screenshot({path:file, omitBackground:false}); };
  const img = s => `<body style="margin:0"><img src="${uri}" width="${s}" height="${s}" style="display:block"></body>`;
  const sizes = {"apple-touch-icon.png":180,"icon-192.png":192,"icon-512.png":512,"favicon.png":48};
  for (const [n,s] of Object.entries(sizes)) await shot(img(s), s, s, path.join(out,n));
  await shot(img(1024), 1024, 1024, path.join(out,'docs','icon.png'));
  if (wantBanner) await shot(`<body style="margin:0;width:1280px;height:640px;background:#0a0c0e;font-family:'DejaVu Sans',sans-serif;display:flex;align-items:center">
    <img src="${uri}" width="400" height="400" style="margin-left:90px;border-radius:44px">
    <div style="margin-left:60px"><div style="font-size:108px;font-weight:bold;color:#7ee8a2">Mesh<span style="color:#7cc8f0">Hop</span></div>
    <div style="font-size:34px;color:#dce2de;margin-top:20px">A MeshCore terminal for Raspberry Pi</div>
    <div style="font-size:34px;color:#96a29c;margin-top:12px">with an ESP32 or nRF node over USB</div>
    <div style="font-family:'DejaVu Sans Mono',monospace;font-size:28px;color:#c4d6cc;margin-top:44px">$ meshhop <span style="background:#7ee8a2">&nbsp;&nbsp;</span></div></div></body>`, 1280, 640, path.join(out,'docs','banner.png'));
  await b.close();
})();
