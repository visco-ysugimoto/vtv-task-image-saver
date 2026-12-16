"""
タスクのツール構成。

cammaster_seq.log の有効ツールと、同じフォルダの t{task}_{cam}_{row}.tsk
（カメラ・行は 0 始まり）のうちログに無い無効ツールをまとめる。
t{task}.lst の種別 4013 はコメントセルで、ツールファイルを持たない。
列見出しの名称は title に後から入れられる。空なら番号だけ表示する。
"""
from __future__ import annotations

import os
import re
import zipfile
from dataclasses import dataclass, field

from security_limits import read_zip_member_prefix

_HEAD_RE = re.compile(
    r"^\((\d+)\s*,\s*(\d+)\s*:\s*(\d+)\)\s*:\s*(.+?)\s*,\s*name\s*=\s*(.*)$"
)
_SYNC_HEAD_RE = re.compile(
    r"^\((\d+)\s*,\s*(\d+)\s*:\s*(\d+)\)\s*:\s*(.+?)\((master|slave)\)\s*,\s*(.*)$"
)
_SYNC_NAME_RE = re.compile(r"name\s*\(\s*(\d+)\s*\)\s*=\s*([^,]*)")
_LINK_RE = re.compile(
    r",\s*(ref|coor)\(\s*(\d+)\s*,\s*(\d+)\s*\)\s*:\s*name\s*=\s*([^,]*)"
)
# 行番号は 00〜99 の 2 桁だけでなく、100 行目以降は 100, 101… と 3 桁以上になる。
_TSK_RE = re.compile(r"^t(\d+)_(\d+)_(\d+)\.tsk$", re.IGNORECASE)

_TSK_HEADER_BYTES = 4096
_LOG_PREFIX_BYTES = 1_000_000
_LABEL_MAX_CHARS = 80
_LST_RE = re.compile(r"^t\d+\.lst$", re.IGNORECASE)
_LST_MARK = b"\xff\xfe\xff"
_LST_TAIL_BYTES = 60
_LST_MAX_BYTES = 8_000_000
_LST_MAX_ROWS = 5000
_LST_MAX_CAMERAS = 64
# VTV のコメントセル。ツール ID ではなく、本文だけを持つセル。
_COMMENT_TOOL_ID = 4013


@dataclass
class ToolLink:
    """ref / coor が指すツール。カメラと行は 1 始まり。"""

    camera: int
    row: int
    name: str


@dataclass
class ToolCell:
    """グリッド上の 1 ツール。"""

    camera: int
    row: int
    tool_id: int | None
    tool_name: str
    comment: str
    enabled: bool
    ref: ToolLink | None = None
    coor: ToolLink | None = None
    is_comment: bool = False
    sync: bool = False


@dataclass
class CameraColumn:
    """カメラ列。title が空のときは [番号] だけ出す。"""

    number: int
    title: str = ""


@dataclass
class ToolLayout:
    cameras: list[CameraColumn] = field(default_factory=list)
    tools: list[ToolCell] = field(default_factory=list)
    max_row: int = 0

    def tool_at(self, camera: int, row: int) -> ToolCell | None:
        for tool in self.tools:
            if tool.camera == camera and tool.row == row:
                return tool
        return None


def parse_cammaster_seq_text(text: str) -> list[ToolCell]:
    """cammaster_seq.log 本文から有効ツールを出現順に返す。"""
    tools: list[ToolCell] = []
    seen: set[tuple[int, int]] = set()
    if not text:
        return tools
    for line in text.splitlines():
        for tool in _parse_cammaster_entries(line.strip()):
            key = (tool.camera, tool.row)
            if key in seen:
                continue
            seen.add(key)
            tools.append(tool)
    return tools


def load_tool_layout_from_folder(task_dir: str) -> ToolLayout:
    """タスクフォルダ（img の親）からツール構成を読む。"""
    if not task_dir or not os.path.isdir(task_dir):
        return ToolLayout()
    log_path = os.path.join(task_dir, "cammaster_seq.log")
    text = _read_text_file(log_path) if os.path.isfile(log_path) else ""
    tools = parse_cammaster_seq_text(text)
    occupied = {(tool.camera, tool.row) for tool in tools}
    for name in sorted(os.listdir(task_dir)):
        placed = _tsk_position(name)
        if placed is None or placed in occupied:
            continue
        camera, row = placed
        header = _read_file_prefix(os.path.join(task_dir, name), _TSK_HEADER_BYTES)
        tool_name, comment = extract_tsk_labels(header)
        tools.append(_disabled_tool(camera, row, tool_name, comment))
        occupied.add(placed)
    _add_comment_cells(tools, occupied, _read_task_list(task_dir))
    return _build_layout(tools)


def load_tool_layout_from_zip(zip_path: str, task_prefix: str) -> ToolLayout:
    """タスクファイル内の 1 タスクからツール構成を読む。"""
    if not zip_path or not os.path.isfile(zip_path) or not task_prefix:
        return ToolLayout()
    prefix = task_prefix.replace("\\", "/").strip("/")
    with zipfile.ZipFile(zip_path, "r") as zip_ref:
        raw_names = zip_ref.namelist()
        normalized = [name.replace("\\", "/") for name in raw_names]
        log_raw = _find_member(
            normalized,
            raw_names,
            prefix,
            "cammaster_seq.log",
        )
        text = ""
        if log_raw:
            text = _decode_bytes(
                read_zip_member_prefix(zip_ref, log_raw, _LOG_PREFIX_BYTES)
            )
        tools = parse_cammaster_seq_text(text)
        occupied = {(tool.camera, tool.row) for tool in tools}
        tsk_members: list[tuple[str, int, int]] = []
        for norm_name, raw_name in zip(normalized, raw_names):
            if not _is_under_prefix(norm_name, prefix):
                continue
            placed = _tsk_position(os.path.basename(norm_name))
            if placed is None or placed in occupied:
                continue
            tsk_members.append((raw_name, placed[0], placed[1]))
        for raw_name, camera, row in sorted(tsk_members, key=lambda item: (item[1], item[2])):
            key = (camera, row)
            if key in occupied:
                continue
            header = read_zip_member_prefix(zip_ref, raw_name, _TSK_HEADER_BYTES)
            tool_name, comment = extract_tsk_labels(header)
            tools.append(_disabled_tool(camera, row, tool_name, comment))
            occupied.add(key)
        _add_comment_cells(tools, occupied, _read_task_list_zip(zip_ref, normalized, raw_names, prefix))
    return _build_layout(tools)


def extract_tsk_labels(data: bytes) -> tuple[str, str]:
    """tsk 先頭の長さ付き UTF-16 文字列からツール名とコメントを取る。"""
    found: list[str] = []
    size = len(data)
    index = 0
    while index + 6 <= size and len(found) < 2:
        length = int.from_bytes(data[index:index + 4], "little")
        byte_len = length * 2
        end = index + 4 + byte_len
        if 1 <= length <= _LABEL_MAX_CHARS and end <= size:
            text = data[index + 4:end].decode("utf-16-le", errors="ignore")
            if _is_tool_label(text) and len(text) == length:
                found.append(text)
                index = end
                continue
        index += 1
    tool_name = found[0] if found else ""
    comment = found[1] if len(found) > 1 else ""
    return tool_name, comment


def _parse_cammaster_entries(line: str) -> list[ToolCell]:
    sync = _parse_sync_entries(line)
    if sync is not None:
        return sync
    tool = _parse_cammaster_line(line)
    return [tool] if tool is not None else []


def _parse_sync_entries(line: str) -> list[ToolCell] | None:
    """画像取込(master/slave)。master の name(カメラ) が同時取込の各列。"""
    match = _SYNC_HEAD_RE.match(line)
    if match is None:
        return None
    head_camera = int(match.group(1))
    row = int(match.group(2))
    tool_id = int(match.group(3))
    tool_name = match.group(4).strip()
    role = match.group(5)
    rest = match.group(6)
    if row <= 0 or not tool_name:
        return []
    named = [
        (int(item.group(1)), item.group(2).strip())
        for item in _SYNC_NAME_RE.finditer(rest)
    ]
    if role == "master" and named:
        return [
            _sync_cell(camera, row, tool_id, tool_name, comment)
            for camera, comment in named
            if camera > 0
        ]
    comment = rest.split(",", 1)[0].strip()
    if comment.lower().startswith("name="):
        comment = comment.split("=", 1)[1].strip()
    if head_camera <= 0:
        return []
    return [_sync_cell(head_camera, row, tool_id, tool_name, comment)]


def _sync_cell(
    camera: int,
    row: int,
    tool_id: int,
    tool_name: str,
    comment: str,
) -> ToolCell:
    return ToolCell(
        camera=camera,
        row=row,
        tool_id=tool_id,
        tool_name=tool_name,
        comment=comment,
        enabled=True,
        sync=True,
    )


def _parse_cammaster_line(line: str) -> ToolCell | None:
    match = _HEAD_RE.match(line)
    if not match:
        return None
    camera = int(match.group(1))
    row = int(match.group(2))
    tool_id = int(match.group(3))
    tool_name = match.group(4).strip()
    rest = match.group(5)
    links = list(_LINK_RE.finditer(rest))
    if links:
        comment = rest[:links[0].start()].strip()
    else:
        comment = rest.strip()
    ref = None
    coor = None
    for link in links:
        parsed = _parse_link(
            link.group(1),
            int(link.group(2)),
            int(link.group(3)),
            link.group(4),
            camera,
            row,
        )
        if parsed is None:
            continue
        kind, tool_link = parsed
        if kind == "ref":
            ref = tool_link
        else:
            coor = tool_link
    if camera <= 0 or row <= 0 or not tool_name:
        return None
    return ToolCell(
        camera=camera,
        row=row,
        tool_id=tool_id,
        tool_name=tool_name,
        comment=comment,
        enabled=True,
        ref=ref,
        coor=coor,
    )


def _parse_link(
    kind: str,
    camera: int,
    row: int,
    name: str,
    self_camera: int,
    self_row: int,
) -> tuple[str, ToolLink] | None:
    label = name.strip()
    if camera == 0 and row == 0:
        return None
    if not label or label.lower() == "none":
        return None
    if camera == self_camera and row == self_row:
        return None
    if camera <= 0 or row <= 0:
        return None
    return kind, ToolLink(camera=camera, row=row, name=label)


def _tsk_position(filename: str) -> tuple[int, int] | None:
    match = _TSK_RE.match(filename)
    if not match:
        return None
    camera0 = int(match.group(2))
    row0 = int(match.group(3))
    if camera0 == 99:
        return None
    return camera0 + 1, row0 + 1


def _disabled_tool(camera: int, row: int, tool_name: str, comment: str) -> ToolCell:
    return ToolCell(
        camera=camera,
        row=row,
        tool_id=None,
        tool_name=tool_name or "（名称不明）",
        comment=comment,
        enabled=False,
    )


def _add_comment_cells(
    tools: list[ToolCell],
    occupied: set[tuple[int, int]],
    data: bytes,
) -> None:
    """tNN.lst のコメントセルを、ツールが無い位置へ足す。"""
    for cell in parse_task_list(data):
        key = (cell.camera, cell.row)
        if key in occupied:
            continue
        tools.append(cell)
        occupied.add(key)


def parse_task_list(data: bytes) -> list[ToolCell]:
    """tNN.lst からコメントセルを返す。1 カメラの行数はファイル先頭の値。"""
    if not data:
        return []
    first = data.find(_LST_MARK)
    if first < 8:
        return []
    rows = int.from_bytes(data[first - 8:first - 4], "little")
    if not 1 <= rows <= _LST_MAX_ROWS:
        return []
    comments: list[ToolCell] = []
    pos = first
    index = 0
    size = len(data)
    limit = rows * _LST_MAX_CAMERAS
    while pos + 3 <= size and index < limit:
        if index > 0 and index % rows == 0 and data[pos:pos + 3] != _LST_MARK:
            # カメラの境目に、そのカメラの使用行数がある。
            if pos + 7 <= size and data[pos + 4:pos + 7] == _LST_MARK:
                pos += 4
            else:
                break
        pair = _read_string_pair(data, pos)
        if pair is None:
            break
        name, comment, after = pair
        tail_end = after + _LST_TAIL_BYTES
        if tail_end > size or after + 12 > size:
            break
        tool_id = int.from_bytes(data[after + 8:after + 12], "little")
        if tool_id == _COMMENT_TOOL_ID:
            text = name.strip() or comment.strip()
            if text:
                comments.append(
                    ToolCell(
                        camera=index // rows + 1,
                        row=index % rows + 1,
                        tool_id=_COMMENT_TOOL_ID,
                        tool_name="",
                        comment=text,
                        enabled=True,
                        is_comment=True,
                    )
                )
        index += 1
        pos = tail_end
    if index == 0 or index % rows != 0:
        return []
    return comments


def _read_string_pair(data: bytes, pos: int) -> tuple[str, str, int] | None:
    first = _read_marked_string(data, pos)
    if first is None:
        return None
    name, after_name = first
    second = _read_marked_string(data, after_name)
    if second is None:
        return None
    comment, after_comment = second
    return name, comment, after_comment


def _read_marked_string(data: bytes, pos: int) -> tuple[str, int] | None:
    """FF FE FF と 1 バイトの文字数に続く UTF-16 文字列。"""
    if data[pos:pos + 3] != _LST_MARK or pos + 4 > len(data):
        return None
    length = data[pos + 3]
    end = pos + 4 + length * 2
    if end > len(data):
        return None
    text = data[pos + 4:end].decode("utf-16-le", errors="replace")
    if "\ufffd" in text or any(ord(ch) < 32 for ch in text):
        return None
    return text, end


def _task_list_name(folder_name: str, names: list[str]) -> str | None:
    """タスクフォルダ直下の tNN.lst。フォルダ名が番号ならそれを優先する。"""
    found = [name for name in names if _LST_RE.match(os.path.basename(name))]
    if not found:
        return None
    if folder_name.isdigit():
        preferred = f"t{folder_name}.lst".casefold()
        for name in found:
            if os.path.basename(name).casefold() == preferred:
                return name
    if len(found) == 1:
        return found[0]
    return None


def _read_task_list(task_dir: str) -> bytes:
    names = [
        name for name in os.listdir(task_dir)
        if os.path.isfile(os.path.join(task_dir, name))
    ]
    chosen = _task_list_name(os.path.basename(os.path.normpath(task_dir)), names)
    if not chosen:
        return b""
    path = os.path.join(task_dir, chosen)
    if os.path.getsize(path) > _LST_MAX_BYTES:
        return b""
    with open(path, "rb") as file:
        return file.read()


def _read_task_list_zip(
    zip_ref: zipfile.ZipFile,
    normalized: list[str],
    raw_names: list[str],
    prefix: str,
) -> bytes:
    folder_name = os.path.basename(prefix.rstrip("/"))
    direct: list[str] = []
    for norm_name, raw_name in zip(normalized, raw_names):
        if not _is_under_prefix(norm_name, prefix):
            continue
        rest = norm_name[len(prefix):].lstrip("/")
        if not rest or "/" in rest:
            continue
        if _LST_RE.match(rest):
            direct.append(raw_name)
    chosen = _task_list_name(folder_name, direct)
    if not chosen:
        return b""
    info = zip_ref.getinfo(chosen)
    if info.file_size > _LST_MAX_BYTES:
        return b""
    return read_zip_member_prefix(zip_ref, chosen, info.file_size)


def _build_layout(tools: list[ToolCell]) -> ToolLayout:
    cameras = [
        CameraColumn(number=number)
        for number in sorted({tool.camera for tool in tools})
    ]
    max_row = max((tool.row for tool in tools), default=0)
    ordered = sorted(tools, key=lambda tool: (tool.camera, tool.row))
    return ToolLayout(cameras=cameras, tools=ordered, max_row=max_row)


def _is_tool_label(text: str) -> bool:
    """tsk 先頭の候補がツール名/コメントらしいか。傷/異物検査 や 位置決め(GF) も含める。"""
    if not text or len(text) < 2 or any(ch in text for ch in "\\."):
        return False
    has_letter = False
    for ch in text:
        if ch in " +-_/()[]（）":
            continue
        if ch.isdigit():
            continue
        code = ord(ch)
        is_ascii = ("A" <= ch <= "Z") or ("a" <= ch <= "z")
        is_jp = (
            0x3040 <= code <= 0x30FF
            or 0x4E00 <= code <= 0x9FFF
            or 0xFF00 <= code <= 0xFFEF
        )
        if not is_ascii and not is_jp:
            return False
        has_letter = True
    return has_letter


def _is_under_prefix(norm_name: str, prefix: str) -> bool:
    if not prefix:
        return False
    return norm_name == prefix or norm_name.startswith(prefix + "/")


def _find_member(
    normalized: list[str],
    raw_names: list[str],
    prefix: str,
    basename: str,
) -> str | None:
    wanted = basename.casefold()
    exact = f"{prefix}/{basename}" if prefix else basename
    fallback = None
    for norm_name, raw_name in zip(normalized, raw_names):
        if not _is_under_prefix(norm_name, prefix):
            continue
        if os.path.basename(norm_name).casefold() != wanted:
            continue
        if norm_name.casefold() == exact.casefold():
            return raw_name
        if fallback is None:
            fallback = raw_name
    return fallback


def _read_text_file(path: str) -> str:
    with open(path, "rb") as file:
        return _decode_bytes(file.read())


def _read_file_prefix(path: str, max_bytes: int) -> bytes:
    with open(path, "rb") as file:
        return file.read(max_bytes)


def _decode_bytes(data: bytes) -> str:
    for encoding in ("utf-8-sig", "cp932", "utf-8"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")
