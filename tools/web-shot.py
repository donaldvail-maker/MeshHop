#!/usr/bin/env python3
"""Screenshots of the MeshTerm web app (headless Chromium) plus JavaScript errors.
Usage: tools/web-shot.py OUTDIR [--phone] STEP [STEP...]
  STEP = a tab name (home chats nodes map radio status settings packets search: opens it and saves OUTDIR/<tab>.jpg)
       | click:CSS (click an element, e.g. click:#rep)  | js:CODE (run JavaScript)  | type:CSS|TEXT (click then type) | press:KEY (e.g. press:Enter) | wait:MS  | shot:NAME (save OUTDIR/NAME.jpg)
  Example: tools/web-shot.py /tmp/meshterm-dev/w status click:#rep wait:800 shot:report-form
Cards load data after the page opens: a tab shot waits 2.5 s, but slow cards (e.g. "Away from home") can still show a placeholder; add wait:4000 before shot:NAME when judging them.
Run tools/web-session.sh first (login token in /tmp/meshterm-dev/web-token). Wide view is 953x670 (iPad-like), --phone is 390x844, --duo is 376x580 (an iPhone Duo with the phone closed: the small cover screen; the page sits left of a clock widget). --open is the unfolded inner screen (868x670; the clock widget takes the right strip). --size=WxH sets any size.
Prints JS console errors / page errors it saw; empty list = none. Look at the JPGs with the Read tool."""
import sys, os, json
from playwright.sync_api import sync_playwright
args = sys.argv[1:]; out = args.pop(0); duo = "--duo" in args; opn = "--open" in args; phone = "--phone" in args or duo; sz = next((a[7:] for a in args if a.startswith("--size=")), None); tabs = [a for a in args if not a.startswith("--")]
os.makedirs(out, exist_ok=True); tok = open("/tmp/meshterm-dev/web-token").read().strip(); errs = []
with sync_playwright() as p:
    b = p.chromium.launch(executable_path="/usr/bin/chromium", args=["--no-sandbox"])
    ctx = b.new_context(viewport=({"width": int(sz.split("x")[0]), "height": int(sz.split("x")[1])} if sz else {"width": 376, "height": 580} if duo else {"width": 390, "height": 844} if phone else {"width": 868, "height": 670} if opn else {"width": 953, "height": 670}), device_scale_factor=1)
    ctx.add_cookies([{"name": "mt_session", "value": tok, "url": "http://localhost:8080"}])
    pg = ctx.new_page()
    pg.on("pageerror", lambda e: errs.append("pageerror: %s" % e))
    pg.on("console", lambda m: errs.append("console.%s: %s" % (m.type, m.text)) if m.type in ("error", "warning") else None)
    pg.goto("http://localhost:8080/", wait_until="load"); pg.wait_for_timeout(2500)
    def shot(name):
        f = os.path.join(out, "%s%s.jpg" % (name, "-duo" if duo else "-open" if opn else "-phone" if phone else "")); pg.screenshot(path=f, type="jpeg", quality=80); print(f)
    for t in tabs:
        try:
            if t.startswith("click:"): pg.click(t[6:], timeout=5000); pg.wait_for_timeout(1000)
            elif t.startswith("js:"): pg.evaluate(t[3:]); pg.wait_for_timeout(1000)
            elif t.startswith("type:"): sel, _, txt = t[5:].partition("|"); pg.click(sel, timeout=5000); pg.keyboard.type(txt, delay=15)
            elif t.startswith("press:"): pg.keyboard.press(t[6:]); pg.wait_for_timeout(500)
            elif t.startswith("wait:"): pg.wait_for_timeout(int(t[5:]))
            elif t.startswith("shot:"): shot(t[5:])
            else: pg.evaluate("go(%s)" % json.dumps(t)); pg.wait_for_timeout(2500); shot(t)
        except Exception as e: errs.append("step %s failed: %s" % (t, str(e)[:150]))
    b.close()
print("JS errors:", json.dumps(errs[:20], indent=1) if errs else "none")
