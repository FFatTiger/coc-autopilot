import sys, glob, os, json
sys.path.insert(0,'/home/claude/Documents/program/coc-autopilot')
import cv2
import coc_backend_mem as M
rows=[]
for p in sorted(glob.glob('/home/claude/Documents/program/coc-autopilot/history/*/*.jpg')):
    img = cv2.imread(p)
    if img is None:
        rows.append((p,'READFAIL','','')); continue
    k, j = M.village_probe(img)
    rows.append((os.path.relpath(p,'/home/claude/Documents/program/coc-autopilot'), k, f'{img.shape[1]}x{img.shape[0]}', j[:70]))
for r in rows:
    print(f'{r[0]:42s} {r[1]:9s} {r[2]:10s} {r[3]}')
