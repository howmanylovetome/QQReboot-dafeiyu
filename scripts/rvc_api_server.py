#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
RVC 真唱适配器（可选组件）

sing / radio 插件会 POST 到这个服务：
    POST /infer   multipart/form-data
    fields: audio(文件), model_name, pitch(int), f0_method, index_rate, protect
    返回: audio/wav 字节流（插件也接受 JSON {"audio": base64}）

依赖（自行安装，需要 NVIDIA GPU）：
    python -m pip install rvc-python fastapi uvicorn python-multipart

启动：
    python rvc_api_server.py --models E:/bots/dafeiyu/rvc/models --port 7865 --device cuda:0

注意：本文件只是把 rvc-python 包装成 HTTP 的薄适配层，
      模型权重与 RVC 环境需用户自备，仓库不分发任何 .pth/.index。
      服务不可用时插件会自动降级为清唱，不影响主流程。
"""
import argparse
import glob
import io
import os
import sys
import tempfile

try:
    from fastapi import FastAPI, File, Form, UploadFile
    from fastapi.responses import JSONResponse, Response
    import uvicorn
except ImportError:
    sys.exit("缺少依赖：python -m pip install fastapi uvicorn python-multipart")

app = FastAPI(title="DaFeiYu RVC Adapter")

STATE = {"models": "", "device": "cuda:0", "engine": {}, "loaded": None}


def get_engine(model_name: str):
    """按需加载并缓存 RVC 模型。"""
    if STATE["loaded"] == model_name and model_name in STATE["engine"]:
        return STATE["engine"][model_name]

    try:
        from rvc_python.infer import RVCInference
    except ImportError:
        raise RuntimeError("未安装 rvc-python：python -m pip install rvc-python")

    pth = os.path.join(STATE["models"], model_name + ".pth")
    if not os.path.isfile(pth):
        raise RuntimeError(f"模型不存在：{pth}")

    idx_candidates = glob.glob(os.path.join(STATE["models"], model_name + ".index"))
    engine = RVCInference(device=STATE["device"])
    engine.load_model(pth, index_path=(idx_candidates[0] if idx_candidates else ""))
    STATE["engine"][model_name] = engine
    STATE["loaded"] = model_name
    return engine


@app.get("/health")
def health():
    models = []
    if STATE["models"] and os.path.isdir(STATE["models"]):
        models = [os.path.splitext(os.path.basename(p))[0]
                  for p in glob.glob(os.path.join(STATE["models"], "*.pth"))]
    return {"ok": True, "device": STATE["device"], "models": models}


@app.post("/infer")
async def infer(
    audio: UploadFile = File(...),
    model_name: str = Form(""),
    pitch: int = Form(0),
    f0_method: str = Form("rmvpe"),
    index_rate: float = Form(0.75),
    protect: float = Form(0.33),
):
    if not model_name:
        return JSONResponse({"error": "model_name 为空"}, status_code=400)

    data = await audio.read()
    if not data:
        return JSONResponse({"error": "空音频"}, status_code=400)

    tmp_in = tempfile.NamedTemporaryFile(delete=False, suffix=".wav")
    tmp_out = tempfile.NamedTemporaryFile(delete=False, suffix=".wav")
    tmp_in.close()
    tmp_out.close()
    try:
        with open(tmp_in.name, "wb") as f:
            f.write(data)

        engine = get_engine(model_name)
        engine.set_params(pitch=int(pitch), f0method=f0_method,
                          index_rate=float(index_rate), protect=float(protect))
        engine.infer_file(tmp_in.name, tmp_out.name)

        with open(tmp_out.name, "rb") as f:
            wav = f.read()
        if not wav:
            return JSONResponse({"error": "推理结果为空"}, status_code=500)
        return Response(content=wav, media_type="audio/wav")
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
    finally:
        for p in (tmp_in.name, tmp_out.name):
            try:
                os.remove(p)
            except OSError:
                pass


def main():
    ap = argparse.ArgumentParser(description="DaFeiYu RVC HTTP adapter")
    ap.add_argument("--models", required=True, help="存放 <model>.pth / <model>.index 的目录")
    ap.add_argument("--port", type=int, default=7865)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--device", default="cuda:0")
    args = ap.parse_args()

    STATE["models"] = os.path.abspath(args.models)
    STATE["device"] = args.device
    print(f"[READY] http://{args.host}:{args.port}  models={STATE['models']}  device={args.device}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
