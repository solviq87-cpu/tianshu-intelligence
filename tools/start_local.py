"""Local engineering bundle. Use the existing CLI and its original owner prompts."""
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile


def _directory(path):
    if path.is_symlink() or path.resolve() != path.absolute():
        raise ValueError("请使用本人的 Linux 主目录，不经链接或共享目录。")
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("天枢文件夹须仅本人可读写。未自动改变现有权限。")


def prepare(bundle, home):
    """Check the exact exported bytes. A checksum is not a release authorization."""
    check = (bundle / "current.sha256").read_text(encoding="ascii").strip()
    match = re.fullmatch(r"([a-f0-9]{64})  (tianshu-dev-[a-f0-9]{12})\.zip", check)
    if not match:
        raise ValueError("工程包摘要格式不符。请使用完整的本机包。")
    expected, name = match.groups()
    archive = bundle / (name + ".zip")
    if archive.is_symlink() or not archive.is_file():
        raise ValueError("找不到对应版本的原始工程包。")
    raw = archive.read_bytes()
    if sha256(raw).hexdigest() != expected:
        raise ValueError("工程包校验失败，未启动。")
    root = home / "Tianshu"
    project = root / name
    with ZipFile(BytesIO(raw)) as source:
        commit = source.comment.decode("ascii")
        if not re.fullmatch("[0-9a-f]{40}", commit) or name != "tianshu-dev-" + commit[:12]:
            raise ValueError("工程包提交与目录名称不符。")
        files = set()
        for entry in source.infolist():
            path = Path(entry.filename)
            if (not entry.filename.startswith(name + "/") or ".." in path.parts
                    or "\\" in entry.filename or path in files or stat.S_ISLNK(entry.external_attr >> 16)):
                raise ValueError("工程包内路径异常。")
            files.add(path)
        if Path(name, "tianshu", "__main__.py") not in files or source.testzip() is not None:
            raise ValueError("工程包不完整。")
        _directory(root)
        if project.is_symlink():
            raise ValueError("工程目录不能使用链接。")
        if not project.exists():
            with TemporaryDirectory(dir=root) as tmp:
                source.extractall(tmp)
                (Path(tmp) / name).rename(project)
        # Do not replace modified trees, follow links, or load foreign Python modules.
        for item in project.rglob("*"):
            relative = item.relative_to(root)
            if item.is_symlink() or (relative not in files and relative.parts[1] != "runtime"):
                raise ValueError("现有目录内有其他内容。请先核对原目录，未覆盖任何文件。")
        for entry in source.infolist():
            if entry.is_dir():
                continue
            item = root / entry.filename
            if not item.is_file() or item.read_bytes() != source.read(entry):
                raise ValueError("原目录与固定版本不同。请保留原目录并核对，未覆盖任何文件。")
    return project


def _run(project, *args):
    # Retain the controlling terminal. Credentials and pairing codes never pass
    # through this launcher, arguments, temporary files or captured output.
    main = "import os,runpy,sys;sys.path.insert(0,os.getcwd());runpy.run_module('tianshu',run_name='__main__')"
    return subprocess.run([sys.executable, "-I", "-B", "-c", main, *args], cwd=project).returncode == 0


def _workbench(project, db):
    from tianshu.owner import configured
    if not configured(db):
        if db.exists() or any(db.parent.glob("*.sqlite")):
            raise ValueError("已有业务库但未确认本人绑定。请核对原库和身份目录，未新建。")
        if input("仅首次使用。若已有其他天枢目录请退出。确认在此新建身份请输入 新建　") != "新建":
            return
        if not _run(project, "owner", "init", "--db", db) or not configured(db):
            return
        input("已将恢复码另行离线保管后，按回车配对本机浏览器。")
        pair = True
    else:
        pair = input("浏览器已配对请按回车，需新配对请输入 P　").lower() == "p"
    if pair and not _run(project, "owner", "pair", "--db", db):
        return
    print("仅打开本次成功启动后显示的本机地址。按 Ctrl+C 返回菜单。")
    _run(project, "serve", "--port", "3001", "--db", db)


def choose(project, choice):
    if choice == "5":
        print("合成样例，不使用本人行情。按 Ctrl+C 返回菜单。")
        _run(project, "demo")
        return
    if choice == "6":
        # User-initiated loopback reachability only. No HTTP, RPC or quote.
        try:
            with socket.create_connection(("127.0.0.1", 17709), timeout=2):
                print("同机端口可达。未发送行情请求，尚未核实服务身份或权限。")
        except OSError:
            print("当前环境未连到通达信同机端口。请核对已登录的终端与本机回环，不要开放公网端口。")
        return
    if choice not in ("1", "2", "3", "4"):
        return
    private = project.parent / "private"
    _directory(private)
    db = private / "tianshu.sqlite"
    if choice == "1":
        _workbench(project, db)
    elif choice == "2":
        profile = private / "collection.json"
        if not profile.is_file() or profile.is_symlink():
            print("缺本人核准的本机采集配置。请先在此机完成来源和许可核对。未请求行情。")
            return
        print("仅在本机已核准自动取数、本地分析留档和零新增费用时授权。后台不会启动通知。")
        _run(project, "schedule", profile, "--background", "--db", db)
    elif choice == "3":
        _run(project, "schedule", "--stop", "--db", db)
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        copy = private / ("backup-" + stamp + ".sqlite")
        if _run(project, "backup", db, copy) and copy.is_file():
            print("业务库副本", copy.name, "。本人凭据和采集记录仍在原目录。")


def main():
    os.umask(0o077)
    if sys.version_info < (3, 11) or os.name != "posix" or not hasattr(os, "fork"):
        raise ValueError("请在本人已有的 Linux 或 WSL 环境使用 Python 3.11 以上版本。")
    if os.geteuid() == 0 or not all(s.isatty() for s in (sys.stdin, sys.stdout, sys.stderr)):
        raise ValueError("请以本人的普通用户在本机交互终端打开，勿使用管理员、管道或重定向。")
    project = prepare(Path(__file__).resolve().parent, Path.home())
    sys.path.insert(0, str(project))
    print("天枢智策 · 本机工程版", project.name, "　未自动取数")
    print("沿用", project.parent / "private", "。已有其他私有库请退出，沿用原库。")
    while True:
        print("\n1  本人工作台与首次配对       2  启动已核准的后台采集")
        print("3  停止后台采集               4  备份现有业务库")
        print("5  打开合成样例               6  仅检查通达信同机端口")
        print("0  退出菜单，已启动的后台采集继续运行")
        choice = input("请选择　").strip()
        if choice == "0":
            return
        try:
            choose(project, choice)
        except KeyboardInterrupt:
            print("\n已返回菜单。")
        except ValueError as error:
            print(error)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        pass
    except (OSError, BadZipFile, ImportError):
        sys.exit("请核对完整本机包、Linux 主目录、文件权限和 Python 标准库。")
    except ValueError as error:
        sys.exit(str(error))
