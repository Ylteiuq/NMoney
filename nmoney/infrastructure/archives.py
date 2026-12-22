"""只在内存里打开账单 ZIP。压缩包内的文件名从不用于写入磁盘。"""

import ctypes as ct
from io import BytesIO
from pathlib import PurePosixPath
from stat import S_ISLNK
import sys
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED, ZIP_STORED
from zlib import error as ZlibError

from ..models.statement import MAX_FILE


BAD_CODE = "解压码不正确或压缩包已损坏，请核对这份账单的解压码。"


def _read_aes(data, password, size):
    """Python zipfile 不支持 WinZip AES。Mac 用系统 libarchive，解压码不经过命令行。"""
    if sys.platform != "darwin":
        raise ValueError("此系统请先解压 AES 压缩包，再导入 XLSX 或 CSV。")
    lib = ct.CDLL("/usr/lib/libarchive.dylib")

    def bind(name, result, *args):
        func = getattr(lib, "archive_read_" + name)
        func.restype, func.argtypes = result, args
        return func

    ptr = ct.c_void_p
    new = bind("new", ptr)
    enable = bind("support_format_zip", ct.c_int, ptr)
    unlock = bind("add_passphrase", ct.c_int, ptr, ct.c_char_p)
    start = bind("open_memory", ct.c_int, ptr, ptr, ct.c_size_t)
    header = bind("next_header", ct.c_int, ptr, ct.POINTER(ptr))
    read = bind("data", ct.c_ssize_t, ptr, ptr, ct.c_size_t)
    free = bind("free", ct.c_int, ptr)
    archive = new()
    if not archive:
        raise ValueError("无法初始化 ZIP 读取器。")
    try:
        entry = ptr()
        if (enable(archive) or unlock(archive, password) or start(archive, data, len(data))
                or header(archive, ct.byref(entry))):
            raise ValueError("无法读取 AES 压缩包，请先解压再导入。")
        # 多读一个字节，确保校验到文件末尾，同时限制不实的解压长度。
        buf = ct.create_string_buffer(size + 1)
        if read(archive, buf, size + 1) != size or header(archive, ct.byref(entry)) != 1:
            raise ValueError(BAD_CODE)
        return buf.raw[:size]
    finally:
        free(archive)


def _validate(entry):
    name = PurePosixPath(entry.filename)
    if (name.name != entry.orig_filename or "\\" in name.name or name.suffix.lower() not in (".csv", ".xlsx")
            or entry.is_dir() or S_ISLNK(entry.external_attr >> 16)):
        raise ValueError("请选择「用于个人对账」的 ZIP，内含一份 XLSX 或 CSV。")
    if not 0 < entry.file_size <= MAX_FILE:
        raise ValueError("压缩包内的明细为空或超过 16 MB，请缩短导出时段。")
    if entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED, 99):
        raise ValueError("不支持这种 ZIP 压缩方式，请先解压再导入。")


def encrypted_member(data):
    """收件时仅检查 ZIP 目录，既不索取解压码，也不解压邮件里的文件。"""
    if 0 < len(data) <= MAX_FILE:
        try:
            with ZipFile(BytesIO(data)) as archive:
                if len(archive.infolist()) != 1:
                    return None
                entry, = archive.infolist()
                _validate(entry)
                if entry.flag_bits & 1:
                    return entry.filename
        except (BadZipFile, ValueError, OSError, EOFError, RuntimeError):
            pass
    return None


def unpack_statements(data, code):
    """个人账单只收单文件。多文件只交给支付宝网页账单解析器逐日核对。"""
    if len(code) > 128 or "\x00" in code:
        raise ValueError("请检查账单解压码。")
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = archive.infolist()
            if not entries or len(entries) > 732 or sum(e.file_size for e in entries) > MAX_FILE:
                raise ValueError("ZIP 内容为空、过多或合计超过 16 MB，请缩短导出时段。")
            for entry in entries:
                _validate(entry)
            if len(entries) > 1:
                files = []
                for entry in entries:
                    if entry.flag_bits & 1 or entry.compress_type == 99 or not entry.filename.lower().endswith(".csv"):
                        raise ValueError("仅支持支付宝网页的多日账务 ZIP，其他账单请分别导入。")
                    # 支付宝网页按 GBK 编码文件名，zipfile 无 UTF-8 标记时按 CP437 解码。
                    name = entry.filename
                    if not entry.flag_bits & 0x800:
                        name = name.encode("cp437").decode("gb18030")
                    files.append((name, archive.read(entry)))
                return files
            entry, = entries
            if (entry.flag_bits & 1 or entry.compress_type == 99) and not code:
                raise ValueError("请输入支付应用提供的本次账单解压码。")
            password = code.encode("utf-8")
            if entry.compress_type == 99:  # WinZip AES
                return [(entry.filename, _read_aes(data, password, entry.file_size))]
            return [(entry.filename, archive.read(entry, pwd=password))]
    except (BadZipFile, RuntimeError, ZlibError, EOFError, OSError, UnicodeError):
        raise ValueError(BAD_CODE if code else "无法读取 ZIP，请重新下载原始账单。") from None
