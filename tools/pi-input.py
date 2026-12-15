#!/usr/bin/env python3
"""Client: pi-input.py OP [OP...]  (starts the daemon if needed). Ops: f1..f8 esc f12 (keys), k:CODE, h, g:X,Y, c, d:DX,DY, s:N, wS"""
import socket, subprocess, sys, os, time
KEYS={"esc":1,"f1":59,"f2":60,"f3":61,"f4":62,"f5":63,"f6":64,"f7":65,"f8":66,"f12":88,"enter":28}
P="/tmp/pi-input.sock"
def up():
    try: s=socket.socket(socket.AF_UNIX); s.connect(P); s.close(); return True
    except OSError: return False
if not up():
    subprocess.Popen(["sudo","-n","nohup","python3",os.path.join(os.path.dirname(os.path.abspath(__file__)),"pi-inputd.py")],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,stdin=subprocess.DEVNULL,start_new_session=True)
    for _ in range(40):
        time.sleep(1)
        if up(): break
    time.sleep(2)
ops=[("k:%d"%KEYS[a]) if a in KEYS else (a.replace(" ","\x01") if a.startswith("t:") else a) for a in sys.argv[1:]]
s=socket.socket(socket.AF_UNIX); s.connect(P); s.sendall((" ".join(ops)).encode()); s.shutdown(socket.SHUT_WR)
try: print(s.recv(10).decode())
except OSError: print('no reply')
