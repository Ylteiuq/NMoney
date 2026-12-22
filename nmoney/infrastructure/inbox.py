"""每本账本的本地收件目录。页面只能选择服务端已列出的 ZIP。"""

from hashlib import sha256
import os
from pathlib import Path
import re
from stat import S_ISREG
from tempfile import NamedTemporaryFile

from ..models.statement import MAX_FILE
from .archives import encrypted_member


ALIPAY_DOWNLOAD = re.compile(
    r"[0-9]{16,24}_([0-9]{4}-[0-9]{2}-[0-9]{2})_([0-9]{4}-[0-9]{2}-[0-9]{2})_业务账单(?: \([0-9]+\))?\.zip", re.I
)


def _file_id(path, info):
    # 同名附件被替换后，旧页面上的解压码不能用于新文件。
    version = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return sha256(os.fsencode(path.name) + repr(version).encode()).hexdigest()


class Inbox:
    def __init__(self, db_path, downloads=None):
        self.directory = Path(str(Path(db_path).resolve()) + ".inbox")
        self.done = self.directory / "已导入"
        self.downloads = downloads if downloads is not None else Path.home() / "Downloads"

    def prepare(self):
        if self.directory.is_symlink():
            raise OSError("请使用实际的本地收件目录。")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    def pending(self):
        self.prepare()
        return {key: path for key, path, _ in self._list(self.directory)}

    @staticmethod
    def _list(directory, pattern=None):
        for path in sorted(directory.iterdir()):
            if path.name.startswith(".") or path.suffix.lower() != ".zip" or (pattern and not pattern.fullmatch(path.name)):
                continue
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if S_ISREG(info.st_mode) and info.st_size:
                yield _file_id(path, info), path, info.st_mtime_ns

    def recent_downloads(self):
        """只查下载目录顶层的支付宝业务账单，选中前不打开文件。"""
        if self.downloads.is_symlink() or not self.downloads.is_dir():
            return {}
        files = sorted(self._list(self.downloads, ALIPAY_DOWNLOAD), key=lambda item: item[2], reverse=True)
        return {key: path for key, path, _ in files[:3]}

    def download_choices(self):
        files = []
        for key, path in self.recent_downloads().items():
            start, end = ALIPAY_DOWNLOAD.fullmatch(path.name).groups()
            files.append(dict(id=key, name=f"支付宝网页账单 {start} 至 {end}", download=True))
        return files

    def receive(self, data):
        """只接收符合格式的加密附件。文件名由本机构造，按内容识别已收和已归档的附件。"""
        member = encrypted_member(data)
        if not member:
            return False
        self.prepare()
        if self.done.is_symlink():
            raise OSError("请使用实际的归档目录。")
        platform = next((p for p in ("微信", "支付宝") if p in member), Path(member).suffix.upper()[1:])
        dates = re.search(r"[0-9]{8}-[0-9]{8}", member)
        label = platform + ("-" + dates[0] if dates else "")
        name = f"{label}-{sha256(data).hexdigest()[:24]}.zip"
        target = self.directory / name
        if target.exists() or any(self.done.glob("*-" + name)):
            return False
        # 写完才发布，不覆盖已有文件。临时文件和最后的 ZIP 仅当前用户可读写。
        with NamedTemporaryFile(dir=self.directory) as tmp:
            tmp.write(data)
            tmp.flush()
            try:
                os.link(tmp.name, target)
            except FileExistsError:
                return False
        return True

    def read(self, file_id, *, download=False):
        path = (self.recent_downloads() if download else self.pending()).get(file_id)
        if path:
            flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(path, flags), "rb") as stream:
                if _file_id(path, os.fstat(stream.fileno())) == file_id:
                    data = stream.read(MAX_FILE + 1)
                    if _file_id(path, os.fstat(stream.fileno())) == file_id:
                        return data
        raise ValueError("文件已变更，请刷新后重新选择。")

    def archive(self, file_id):
        """只在导入事务提交后归档。预览、解压失败和导入失败都保留原位。"""
        path = self.pending().get(file_id)
        if path is None:
            raise OSError("待归档的文件已变更。")
        self.done.mkdir(mode=0o700, exist_ok=True)
        target = self.done / f"{file_id[:12]}-{path.name}"
        if self.done.is_symlink() or target.is_symlink() or target.exists():
            raise OSError("无法安全归档附件。")
        path.rename(target)
