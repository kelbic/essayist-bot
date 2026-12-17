#!/usr/bin/env python3
"""Minimal fal.ai queue client via curl (key is injected by the session proxy)."""
import json, subprocess, sys, time, pathlib

def _curl(args, data=None):
    cmd = ["curl", "-sS", "-m", "120", "-H", "Authorization: Key proxy-injected"] + args
    if data is not None:
        cmd += ["-H", "Content-Type: application/json", "-d", json.dumps(data, ensure_ascii=False)]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        raise RuntimeError(out.stderr)
    try:
        return json.loads(out.stdout)
    except Exception:
        raise RuntimeError(out.stdout[:500])

def run(model, payload, timeout=900):
    sub = _curl(["-X", "POST", f"https://queue.fal.run/{model}"], payload)
    if "status_url" not in sub:
        raise RuntimeError(json.dumps(sub)[:800])
    t0 = time.time()
    while True:
        st = _curl([sub["status_url"]])
        s = st.get("status")
        if s == "COMPLETED":
            break
        if s not in ("IN_QUEUE", "IN_PROGRESS"):
            raise RuntimeError(json.dumps(st)[:800])
        if time.time() - t0 > timeout:
            raise TimeoutError(model)
        time.sleep(3)
    return _curl([sub["response_url"]])

def download(url, dst):
    subprocess.run(["curl", "-sS", "-m", "300", "-L", "-o", str(dst), url], check=True)
    return dst

if __name__ == "__main__":
    model, payload_file, out = sys.argv[1], sys.argv[2], sys.argv[3]
    payload = json.loads(pathlib.Path(payload_file).read_text("utf-8"))
    res = run(model, payload)
    pathlib.Path(out + ".json").write_text(json.dumps(res, ensure_ascii=False, indent=1), "utf-8")
    url = (res.get("images") or [{}])[0].get("url") or (res.get("video") or {}).get("url")
    download(url, out)
    print("ok", out)
