"""按 Markdown 标题层级和分隔符递归切片，保留原文且不生成重叠。

核心方法：split_text 校验输入并返回字符串列表；heading_boundaries 忽略代码围栏内
的伪标题；split_ranges 合并相邻短段，只对超长段递归，最后按字符长度兜底。
默认每片至多 500 个 Python 字符，不负责业务层的总字数和切片数限制。
"""
from bisect import bisect_left, bisect_right
import re


SEPARATORS = (
    r"\r?\n(?:[^\S\r\n]*\r?\n)+",
    r"\r\n|[\r\n]",
    r"(?:[。！？!?；;…]+|(?<!\d)\.+(?!\d))[\"'”’」』）)\]]*",
    r"[，,、]+",
    r"[^\S\r\n]+",
)


def heading_boundaries(text):
    """返回六级 ATX 标题的原文起点，围栏状态只在完整原文上扫描一次。"""
    boundaries = [[] for _ in range(6)]
    fence = None
    offset = 0
    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        marker = re.match(r" {0,3}(`{3,}|~{3,})(.*)$", content)
        if fence:
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not marker[2].strip()):
                fence = None
        elif marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
        else:
            heading = re.match(r" {0,3}(#{1,6})(?:[ \t]+|$)", content)
            if heading:
                boundaries[len(heading[1]) - 1].append(offset)
        offset += len(line)
    return boundaries


def split_ranges(start, end, size, boundaries, level=0):
    """按优先级递归原文区间；短段合并不跨越已递归拆开的长段。"""
    if end - start <= size:
        yield start, end
        return
    if level == len(boundaries):
        for offset in range(start, end, size):
            yield offset, min(offset + size, end)
        return
    positions = boundaries[level]
    cuts = positions[bisect_right(positions, start):bisect_left(positions, end)]
    if not cuts:
        yield from split_ranges(start, end, size, boundaries, level + 1)
        return
    chunk_start = part_start = start
    for part_end in (*cuts, end):
        if part_end - part_start > size:
            if chunk_start < part_start:
                yield chunk_start, part_start
            yield from split_ranges(part_start, part_end, size, boundaries, level + 1)
            chunk_start = part_end
        elif part_end - chunk_start > size:
            yield chunk_start, part_start
            chunk_start = part_start
        part_start = part_end
    if chunk_start < end:
        yield chunk_start, end


def split_text(text, size=500):
    """按标题、段落、换行、标点及空白递归拆分，最终按字符截断。

    空白文本返回空列表；其他输入保持 ''.join(chunks) == text，每片不超过 size。
    非字符串或 size 不是正整数时抛 ValueError。
    """
    if not isinstance(text, str) or type(size) is not int or size <= 0:
        raise ValueError("无效的切片参数")
    if not text.strip():
        return []
    if len(text) <= size:
        return [text]
    boundaries = heading_boundaries(text)
    boundaries.extend([match.end() for match in re.finditer(pattern, text)]
                      for pattern in SEPARATORS)
    return [text[start:end] for start, end in split_ranges(0, len(text), size, boundaries)]
