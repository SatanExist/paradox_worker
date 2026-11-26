# Joint roles for the rings by the SHAPE of the bone tree, not by bone names: the same humanoid rule the auto-rig uses
# for Rig type: Human (tools_rig/rename.py label(): pelvis with spine up + 2 legs down, chest with neck + 2 arms, a limb
# on each side; no proportion limits). So any rig works: SkinTokens creature rigs (no names), Mixamo with or without
# the "mixamorig:" prefix, Unreal, Rigify. Writes <out_dir>/segs.txt + parents.txt with the role names (Mixamo style)
# for rings3.py; bones without a role keep their name (prefixed if it would clash with a role name).
# python roles.py segs.txt parents.txt out_dir   -> prints "ROLES humanoid ..." or "ROLES none: <reason>"
import os, sys
import numpy as np
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'tools_rig'))
from rename import label  # noqa: E402

segs, pars, out = sys.argv[1:4]
rows = [l.split() for l in open(segs) if l.strip()]
names = [r[0] for r in rows]
pos = np.array([[float(x) for x in r[1:4]] for r in rows])          # bone heads, glTF Y-up (as prep_model.py writes)
par = dict(l.split() for l in open(pars) if l.strip())
idx = {n: i for i, n in enumerate(names)}
parents = np.array([idx.get(par.get(n, '-'), -1) for n in names])
need = ['LeftArm', 'LeftForeArm', 'LeftHand', 'RightArm', 'RightForeArm', 'RightHand', 'LeftUpLeg', 'LeftLeg',
        'LeftFoot', 'RightUpLeg', 'RightLeg', 'RightFoot']
# 1) the rig already says it: standard (Mixamo) names, a namespace like "mixamorig:" stripped (as Unity's Humanoid
#    auto-mapping trusts names first and falls back to the hierarchy)
plain = {n: n.split(':')[-1] for n in names}
if all(x in plain.values() for x in need) and len(set(plain.values())) == len(names):
    role, how = plain, 'names'
else:
    # 2) no usable names: roles by the shape of the bone tree
    res, why = label(pos, parents)
    if res is None:
        print(f'ROLES none: {why}')
        sys.exit(0)
    role, how = {names[i]: r for i, r in res[0].items()}, 'tree shape'
taken = set(role.values())
new = {n: role.get(n, ('_' + n) if n in taken else n) for n in names}
os.makedirs(out, exist_ok=True)
with open(os.path.join(out, 'segs.txt'), 'w', newline='\n') as f:
    f.write(''.join(f'{new[r[0]]} ' + ' '.join(r[1:]) + '\n' for r in rows))
with open(os.path.join(out, 'parents.txt'), 'w', newline='\n') as f:
    f.write(''.join(f'{new[n]} {new.get(par.get(n, "-"), "-")}\n' for n in names))
renamed = sum(1 for n in names if new[n] != n)
print(f'ROLES humanoid by {how}: {renamed} bones renamed, missing {[x for x in need if x not in taken]}')
