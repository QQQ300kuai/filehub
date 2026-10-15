import hashlib
import hmac
import os
import secrets
import shutil
import time
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

USER = os.environ.get("FILEHUB_USER", "admin")
PASSWORD = os.environ.get("FILEHUB_PASSWORD")
if not PASSWORD:
    raise SystemExit("请先设置环境变量 FILEHUB_PASSWORD")

DATA = Path(os.environ.get("DATA_DIR", "./data"))
DATA.mkdir(parents=True, exist_ok=True)
FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
KEY = hashlib.sha256(("filehub:" + PASSWORD).encode()).digest()
TOKEN_TTL = 7 * 24 * 3600
TMP_PREFIX = ".upload-"

app = FastAPI()


def make_token() -> str:
    exp = str(int(time.time()) + TOKEN_TTL)
    return f"{exp}.{hmac.new(KEY, exp.encode(), 'sha256').hexdigest()}"


def token_valid(token: str) -> bool:
    try:
        exp, sig = token.split(".")
        good = hmac.new(KEY, exp.encode(), "sha256").hexdigest()
        return hmac.compare_digest(sig.encode(), good.encode()) and int(exp) > time.time()
    except ValueError:
        return False


def require_auth(request: Request, token: str | None = Query(None)):
    header = request.headers.get("authorization", "")
    t = header[7:] if header.startswith("Bearer ") else token
    if not t or not token_valid(t):
        raise HTTPException(401, "未登录或登录已过期")


def safe_name(name: str | None) -> str:
    name = Path((name or "").replace("\\", "/")).name.strip()
    if name in ("", ".", "..") or name.startswith(TMP_PREFIX):
        raise HTTPException(400, "文件名不合法")
    return name


def unique_path(name: str) -> Path:
    p = DATA / name
    i = 1
    while p.exists():
        p = DATA / f"{Path(name).stem} ({i}){Path(name).suffix}"
        i += 1
    return p


class Login(BaseModel):
    username: str
    password: str


@app.post("/api/login")
def login(body: Login):
    ok = hmac.compare_digest(body.username.encode(), USER.encode()) & hmac.compare_digest(
        body.password.encode(), PASSWORD.encode()
    )
    if not ok:
        raise HTTPException(401, "用户名或密码错误")
    return {"token": make_token()}


@app.get("/api/files", dependencies=[Depends(require_auth)])
def list_files():
    items = [
        {"name": p.name, "size": p.stat().st_size, "mtime": p.stat().st_mtime}
        for p in DATA.iterdir()
        if p.is_file() and not p.name.startswith(TMP_PREFIX)
    ]
    return sorted(items, key=lambda i: i["mtime"], reverse=True)


@app.post("/api/files", dependencies=[Depends(require_auth)])
def upload(file: UploadFile):
    name = safe_name(file.filename)
    tmp = DATA / f"{TMP_PREFIX}{secrets.token_hex(8)}"
    try:
        with open(tmp, "wb") as out:
            shutil.copyfileobj(file.file, out, 1024 * 1024)
        dest = unique_path(name)
        tmp.rename(dest)
    finally:
        tmp.unlink(missing_ok=True)
    return {"name": dest.name}


@app.get("/api/files/{name}", dependencies=[Depends(require_auth)])
def download(name: str):
    p = DATA / safe_name(name)
    if not p.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(p, filename=p.name)


@app.delete("/api/files/{name}", dependencies=[Depends(require_auth)])
def delete(name: str):
    p = DATA / safe_name(name)
    if not p.is_file():
        raise HTTPException(404, "文件不存在")
    p.unlink()
    return JSONResponse(status_code=200, content={"ok": True})


if FRONTEND.is_dir():
    app.mount("/", StaticFiles(directory=FRONTEND, html=True), name="frontend")
