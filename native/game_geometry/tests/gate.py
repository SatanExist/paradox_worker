"""Run in the tools image with PYTHONPATH=/app. No assets, network or GPU."""
import os
from pathlib import Path
from unittest.mock import patch

from studio_bridge import tools_ops as ops


def check():
    params = dict(bake=True, textureSize=4096, targetTris=20000)
    prim = dict(attributes={"POSITION": 0, "TEXCOORD_0": 1}, material=0)
    model = dict(meshes=[dict(primitives=[prim])], nodes=[dict(mesh=0)], scenes=[dict(nodes=[0])],
                 accessors=[dict(componentType=5126, min=[-1]*3, max=[1]*3)], textures=[{}],
                 materials=[dict(pbrMetallicRoughness=dict(baseColorTexture=dict(index=0)))])
    path = Path("unused.glb")
    with patch.dict(os.environ), patch.object(ops, "_glb_json", return_value=model) as read:
        os.environ.pop("PW_GAME_GEOMETRY", None)
        assert not ops._geometry_enabled(path, {**params, "geometry": True})
        read.assert_not_called()
        os.environ["PW_GAME_GEOMETRY"] = "1"
        assert ops._geometry_enabled(path, params)
        for budget in (500, 10000, 15001, 200000):
            for size in (512, 1024, 2048, 4096):
                assert ops._geometry_enabled(path, dict(params, targetTris=budget, textureSize=size))
        mat = model["materials"][0]
        with patch.dict(mat, dict(pbrMetallicRoughness={})), patch.dict(prim, dict(attributes={"POSITION": 0})):
            assert ops._geometry_enabled(path, params)
            with patch.dict(prim["attributes"], {"COLOR_0": 1}):
                assert not ops._constant_pbr(prim, mat)
            for slot in ("normalTexture", "emissiveTexture", "occlusionTexture"):
                with patch.dict(mat, {slot: dict(index=0)}):
                    assert not ops._geometry_enabled(path, params)
        for mode in ("MASK", "BLEND"):
            with patch.dict(mat, dict(alphaMode=mode, doubleSided=True)):
                assert ops._geometry_enabled(path, dict(params, textureSize=512))
                with patch.dict(mat, dict(pbrMetallicRoughness=dict(baseColorFactor=[1, 1, 1, .6]))):
                    assert ops._geometry_enabled(path, params)
        with patch.dict(mat, dict(pbrMetallicRoughness=dict(baseColorFactor=[0, 0, 0, 1]),
                                  emissiveTexture=dict(index=0), emissiveFactor=[1, .25, 0])):
            assert ops._geometry_enabled(path, params)
            for changes in (dict(emissiveFactor=[0]*3), dict(emissiveTexture=dict(index=1)),
                            dict(emissiveTexture=dict(index=0, texCoord=1)), dict(alphaMode="UNKNOWN")):
                with patch.dict(mat, changes):
                    assert not ops._geometry_enabled(path, params)
        for option in (dict(bake=False), dict(targetTris=499), dict(targetTris=200001),
                       dict(targetTris=15000.5), dict(targetTris=True), dict(textureSize="2048"),
                       dict(textureSize=256), dict(textureSize=8192),
                       dict(autoBudget=True), dict(maxErrorPct=.1), dict(height=True), dict(lods=True)):
            assert not ops._geometry_enabled(path, {**params, **option})
        for item, changes in (
            (model, dict(skins=[{}])), (model, dict(animations=[{}])), (prim, dict(targets=[{}])),
            (prim, dict(mode=5)), (model, dict(nodes=[dict(mesh=0)]*2)),
            (model["nodes"][0], dict(extensions={"EXT_mesh_gpu_instancing": {}})),
            (model["nodes"][0], dict(scale=[-1, 1, 1])),
            (prim, dict(attributes={"POSITION": 0})),

            (model["accessors"][0], dict(max=[3]*3)),
        ):
            with patch.dict(item, changes):
                assert not ops._geometry_enabled(path, params), changes
        params = dict(params, targetTris=10000, textureSize=2048)
        with (patch.object(ops, "_triangles_in_file", return_value=10001),
              patch.object(ops, "_geometry_blender", return_value="blender"),
              patch.object(ops, "_game_prep", side_effect=RuntimeError("blocked")) as cut):
            try:
                ops._game_prep_job(path, path, params)
            except RuntimeError as err:
                assert str(err) == "blocked"
            else:
                raise AssertionError("silent fallback")
            cut.assert_called_once()
            assert cut.call_args.kwargs["geometry"] and cut.call_args.args[2]["forBake"]
    print("static bake gate passed")


def multi():
    import numpy as np
    from studio_bridge.game_multi import plan, shared, collides, closed
    meshes = [dict(primitives=[dict(attributes={"POSITION": i}, material=0) for i in range(3)])]
    model = dict(meshes=meshes, nodes=[dict(mesh=0)], scenes=[{}], materials=[{}],
                 accessors=[dict(componentType=5126, count=n*3, min=[-1]*3, max=[1]*3)
                            for n in (1000, 3000, 24)])
    assert [p["target"] for p in plan(model, 2024)] == [500, 1500, 24]
    assert plan(model, 1023) == "multi_primitive_min_budget"

    def triangle(v):
        return np.array(v, "f"), np.array([[0, 1, 2]]), True

    a = triangle([[0,0,0], [1,0,0], [0,1,0]])
    b = triangle([[.2,.2,-1], [.2,.2,1], [.3,.3,1]])
    assert not shared([a, b]) and collides([a, b])
    assert shared([a, a])
    x = np.array([[0,0,0], [1,0,0], [0,1,0], [0,0,1], [0,0,0]], "f")
    f = np.array([[0,2,1], [0,1,3], [4,3,2], [1,2,3]])
    assert closed(x, f) and not closed(x, f[:-1])
    assert not collides([a, triangle([[1,1,0], [1,.5,0], [.5,1,0]])])
    print("multi-primitive budget, seams and exact cross-part contact passed")


if __name__ == "__main__":
    check()
    multi()
