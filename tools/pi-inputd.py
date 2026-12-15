#!/usr/bin/env python3
"""Persistent virtual keyboard+mouse for the Pi's screen (run once with sudo -n, in the background).
Listens on /tmp/pi-input.sock; each line is one op: k:CODE (tap key, evdev code)  h  g:X,Y  d:DX,DY  c  s:N  wS.
Reply 'ok' when done. Screen space is 1920x1080."""
import os, socket, struct, fcntl, time
UI_SET_EVBIT=0x40045564; UI_SET_KEYBIT=0x40045565; UI_SET_RELBIT=0x40045566; UI_DEV_CREATE=0x5501
def mk(name, pid, keys, rels):
    fd=os.open("/dev/uinput", os.O_WRONLY)
    for e in ((0,1,2) if rels else (0,1)): fcntl.ioctl(fd, UI_SET_EVBIT, e)
    for k in keys: fcntl.ioctl(fd, UI_SET_KEYBIT, k)
    for r in rels: fcntl.ioctl(fd, UI_SET_RELBIT, r)
    os.write(fd, struct.pack("80sHHHHi", name, 3, 0x1209, pid, 1, 0) + b"\0"*(4*64*4))
    fcntl.ioctl(fd, UI_DEV_CREATE); return fd
kfd=mk(b"meshterm-kbd", 1, range(1,120), ())
mfd=mk(b"meshterm-mouse", 2, [0x110], (0,1,8))
time.sleep(10)
def kev(t,c,v): os.write(kfd, struct.pack("llHHi", 0, 0, t, c, v))
def mev(t,c,v): os.write(mfd, struct.pack("llHHi", 0, 0, t, c, v))

_L="abcdefghijklmnopqrstuvwxyz"
_CODES=dict(zip(_L,[30,48,46,32,18,33,34,35,23,36,37,38,50,49,24,25,16,19,31,20,22,47,17,45,21,44]))
for i,ch in enumerate("1234567890"): _CODES[ch]=2+i
_PLAIN={"-":12,"=":13,"/":53,".":52,",":51,";":39,"'":40,"[":26,"]":27,"\\":43," ":57}
_SHIFT={"_":12,"+":13,"?":53,":":39,"&":8,"!":2,"@":3,"#":4,"$":5,"%":6,"^":7,"*":9,"(":10,")":11,"<":51,">":52,'"':40}
def typetext(t):
    for ch in t:
        sh=False
        if ch.isupper(): sh=True; c=_CODES[ch.lower()]
        elif ch in _CODES: c=_CODES[ch]
        elif ch in _PLAIN: c=_PLAIN[ch]
        elif ch in _SHIFT: sh=True; c=_SHIFT[ch]
        else: continue
        if sh: kev(1,42,1); kev(0,0,0)
        kev(1,c,1); kev(0,0,0); time.sleep(0.03); kev(1,c,0); kev(0,0,0)
        if sh: kev(1,42,0); kev(0,0,0)
        time.sleep(0.03)
def rel(dx, dy):
    while dx or dy:
        sx=max(-40,min(40,dx)); sy=max(-40,min(40,dy)); dx-=sx; dy-=sy
        if sx: mev(2,0,sx)
        if sy: mev(2,1,sy)
        mev(0,0,0); time.sleep(0.004)
def run(a):
    if a.startswith("t:"): typetext(a[2:].replace("\x01"," "))
    elif a.startswith("k:"): c=int(a[2:]); kev(1,c,1); kev(0,0,0); time.sleep(0.08); kev(1,c,0); kev(0,0,0); time.sleep(0.3)
    elif a=="h": rel(-2500,-1500); time.sleep(0.2)
    elif a.startswith("g:"): x,y=map(int,a[2:].split(",")); rel(-2500,-1500); time.sleep(0.2); rel(x,y); time.sleep(0.2)
    elif a.startswith("d:"): x,y=map(int,a[2:].split(",")); rel(x,y); time.sleep(0.1)
    elif a=="c": mev(1,0x110,1); mev(0,0,0); time.sleep(0.08); mev(1,0x110,0); mev(0,0,0); time.sleep(0.4)
    elif a.startswith("s:"): mev(2,8,int(a[2:])); mev(0,0,0); time.sleep(0.3)
    elif a.startswith("w"): time.sleep(float(a[1:]))
P="/tmp/pi-input.sock"
try: os.unlink(P)
except FileNotFoundError: pass
s=socket.socket(socket.AF_UNIX); s.bind(P); os.chmod(P,0o666); s.listen(4)
while True:
    c,_=s.accept()
    try: data=c.makefile().read().split()
    except OSError: c.close(); continue
    for a in data:
        try: run(a)
        except Exception: pass
    try: c.sendall(b"ok")
    except OSError: pass
    c.close()
