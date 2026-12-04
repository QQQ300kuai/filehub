import hashlib
import hmac
import json
import os
import secrets
import shutil
import threading
import time
import zipfile
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StrictBool
from starlette.background import BackgroundTask

USER = os.environ.get("FILEHUB_USER", "admin")
PASSWORD = os.environ.get("FILEHUB_PASSWORD")
if not PASSWORD:
    raise SystemExit("请先设置环境变量 FILEHUB_PASSWORD")

DATA = Path(os.environ.get("DATA_DIR", "./data"))
DATA.mkdir(parents=True, exist_ok=True)
DATA_ROOT = DATA.resolve()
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


def safe_path(rel: str | None, allow_root: bool = False) -> Path:
    """把用户给的相对路径转为 DATA 下的安全路径,拒绝 ..、临时前缀及越界。"""
    parts = [p.strip() for p in (rel or "").replace("\\", "/").split("/")]
    parts = [p for p in parts if p]
    if not parts and not allow_root:
        raise HTTPException(400, "路径不合法")
    for part in parts:
        if part in (".", "..") or part.startswith(TMP_PREFIX) or "\0" in part:
            raise HTTPException(400, "路径不合法")
    p = DATA.joinpath(*parts)
    if not p.resolve().is_relative_to(DATA_ROOT):
        raise HTTPException(400, "路径不合法")
    return p


def rel_of(p: Path) -> str:
    return p.relative_to(DATA).as_posix()


def unique_path(p: Path, is_dir: bool = False) -> Path:
    stem, suffix = (p.name, "") if is_dir else (p.stem, p.suffix)
    i = 1
    while p.exists():
        p = p.with_name(f"{stem} ({i}){suffix}")
        i += 1
    return p


def make_parents(p: Path):
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise HTTPException(400, "目标路径与已有文件冲突")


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
def list_files(path: str = Query("")):
    d = safe_path(path, allow_root=True)
    if not d.is_dir():
        raise HTTPException(404, "目录不存在")
    items = []
    for p in d.iterdir():
        if p.name.startswith(TMP_PREFIX):
            continue
        is_dir = p.is_dir()
        if not is_dir and not p.is_file():
            continue
        st = p.stat()
        items.append({"name": p.name, "is_dir": is_dir, "size": None if is_dir else st.st_size, "mtime": st.st_mtime})
    return sorted(items, key=lambda i: (not i["is_dir"], -i["mtime"]))


@app.post("/api/files", dependencies=[Depends(require_auth)])
def upload(file: UploadFile, path: str | None = Form(None)):
    """path 为相对 DATA 的完整目标路径(含文件名);缺省时用上传文件名。"""
    target = safe_path(path or Path((file.filename or "").replace("\\", "/")).name)
    make_parents(target)
    tmp = DATA / f"{TMP_PREFIX}{secrets.token_hex(8)}"
    try:
        with open(tmp, "wb") as out:
            shutil.copyfileobj(file.file, out, 1024 * 1024)
        dest = unique_path(target)
        tmp.rename(dest)
    finally:
        tmp.unlink(missing_ok=True)
    return {"path": rel_of(dest)}


class Folder(BaseModel):
    path: str


@app.post("/api/folders", dependencies=[Depends(require_auth)])
def create_folder(body: Folder):
    """新建目录;顶层重名时自动追加 (1)、(2) 后缀,返回实际路径。"""
    target = safe_path(body.path)
    make_parents(target)
    dest = unique_path(target, is_dir=True)
    dest.mkdir()
    return {"path": rel_of(dest)}


@app.put("/api/folders", dependencies=[Depends(require_auth)])
def ensure_folder(body: Folder):
    """确保目录(含父级)存在,用于保留上传文件夹中的空目录。"""
    target = safe_path(body.path)
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise HTTPException(400, "目标路径与已有文件冲突")
    return {"path": rel_of(target)}


def zip_dir(src: Path, dest: Path):
    base = src.parent
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
        for root, dirs, files in os.walk(src):
            dirs[:] = [d for d in dirs if not d.startswith(TMP_PREFIX)]
            files = [f for f in files if not f.startswith(TMP_PREFIX)]
            if not dirs and not files:
                z.write(root, Path(root).relative_to(base))
            for f in files:
                fp = Path(root) / f
                if not fp.is_symlink():
                    z.write(fp, fp.relative_to(base))


@app.get("/api/files/{path:path}", dependencies=[Depends(require_auth)])
def download(path: str):
    p = safe_path(path)
    if p.is_file():
        return FileResponse(p, filename=p.name)
    if p.is_dir():
        tmp = DATA / f"{TMP_PREFIX}{secrets.token_hex(8)}.zip"
        try:
            zip_dir(p, tmp)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return FileResponse(tmp, filename=p.name + ".zip", background=BackgroundTask(tmp.unlink, missing_ok=True))
    raise HTTPException(404, "文件不存在")


@app.delete("/api/files/{path:path}", dependencies=[Depends(require_auth)])
def delete(path: str):
    p = safe_path(path)
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    elif p.is_file():
        p.unlink()
    else:
        raise HTTPException(404, "文件不存在")
    return JSONResponse(status_code=200, content={"ok": True})


NOTES_FILE = DATA / f"{TMP_PREFIX}notes.json"  # 借用 TMP_PREFIX,使其在列表和 zip 中隐藏且不可被用户访问
NOTE_MAX = 10000
notes_lock = threading.Lock()


def load_notes() -> list[dict]:
    try:
        return json.loads(NOTES_FILE.read_text("utf-8"))
    except FileNotFoundError:
        return []


def save_notes(notes: list[dict]):
    tmp = DATA / f"{TMP_PREFIX}{secrets.token_hex(8)}"
    try:
        tmp.write_text(json.dumps(notes, ensure_ascii=False), "utf-8")
        tmp.rename(NOTES_FILE)
    finally:
        tmp.unlink(missing_ok=True)


class Note(BaseModel):
    text: str


class NotePin(BaseModel):
    pinned: StrictBool


@app.get("/api/notes", dependencies=[Depends(require_auth)])
def list_notes():
    with notes_lock:
        return sorted(load_notes(), key=lambda n: (not n.get("pinned", False), -n["ts"]))


@app.post("/api/notes", dependencies=[Depends(require_auth)])
def create_note(body: Note):
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "留言不能为空")
    if len(text) > NOTE_MAX:
        raise HTTPException(400, f"留言不能超过 {NOTE_MAX} 字符")
    note = {"id": secrets.token_hex(8), "text": text, "ts": time.time()}
    with notes_lock:
        save_notes(load_notes() + [note])
    return note


@app.patch("/api/notes/{note_id}", dependencies=[Depends(require_auth)])
def set_note_pin(note_id: str, body: NotePin):
    with notes_lock:
        notes = load_notes()
        for note in notes:
            if note["id"] == note_id:
                note["pinned"] = body.pinned
                save_notes(notes)
                return note
    raise HTTPException(404, "留言不存在")


@app.delete("/api/notes/{note_id}", dependencies=[Depends(require_auth)])
def delete_note(note_id: str):
    with notes_lock:
        notes = load_notes()
        left = [n for n in notes if n["id"] != note_id]
        if len(left) == len(notes):
            raise HTTPException(404, "留言不存在")
        save_notes(left)
    return {"ok": True}


if FRONTEND.is_dir():
    app.mount("/", StaticFiles(directory=FRONTEND, html=True), name="frontend")
