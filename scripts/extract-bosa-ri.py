#!/usr/bin/env python3
"""Extract stock `bosa` and `ri` from a Nokia XG-040G-MD/MF/TF whole-flash dump.

On these boards the two partitions are fixed-partitions in the DTS, 256 KiB
each, sitting at:

  * bosa  0x51c0000  optical calibration (ECONET / EN7572, magic 0xaa55)
  * ri    0x5200000  MAC at +0x3e, GPON serial, model string

That is the fast path for a linear data-only dump (programmer `0x0-0x10000000`,
`dd` of `/dev/mtd16` / `all_flash`, web U-Boot 整片备份). The extra tail of a
256 MiB chip past `all_flash` (0xeba0000) is unused and ignored.

If those offsets are empty, already UBI, or shifted, the script falls back to
content search and, if the dump is a converted `ubi` layout, to reconstructing
the UBI volumes named `bosa` / `ri`.

    scripts/extract-bosa-ri.py dump.bin
    scripts/extract-bosa-ri.py dump.bin -o outdir
    scripts/extract-bosa-ri.py dump.bin --bosa bosa.bin --ri ri.bin

Output files are exactly 0x40000 bytes, ready for the web U-Boot
「按卷写入」 page (volumes `bosa` and `ri`). Python 3 standard library only.
"""
import argparse
import mmap
import os
import struct
import sys

BLOCK = 0x20000                 # SPI NAND eraseblock
PAGE, OOB = 2048, 128
PART_SIZE = 0x40000             # both partitions, and the UBI volume size
BOSA_OFF = 0x51c0000
RI_OFF = 0x5200000
MAC_OFF = 0x3e                  # dtsi macaddr@3e / 90_airoha_ubi_mac skip=62
MODEL_OFF = 0x30
STOCK_NEED = RI_OFF + PART_SIZE
UBI_VTBL = 0x7fffefff

SHOW_MAC = False


def die(msg, code=1):
    print('错误: %s' % msg, file=sys.stderr)
    sys.exit(code)


def num(s):
    try:
        return int(s, 0)
    except ValueError:
        raise argparse.ArgumentTypeError('不是数字: %s' % s)


def fmt_mac(raw):
    if raw is None or len(raw) != 6:
        return None
    parts = ['%02x' % b for b in raw]
    if not SHOW_MAC:
        parts[3] = parts[4] = '**'
    return ':'.join(parts)


def mac_ok(raw):
    """Kernel is_valid_ether_addr: not all-zero, not multicast."""
    if raw is None or len(raw) != 6:
        return False
    if raw == b'\x00' * 6 or raw == b'\xff' * 6:
        return False
    return (raw[0] & 1) == 0


def uniform(b):
    return len(b) > 0 and b.count(b[:1]) == len(b)


def used_len(b):
    i = len(b)
    while i and b[i - 1] == 0xff:
        i -= 1
    return i


def ascii_field(b):
    return b.rstrip(b' \0\xff').decode('ascii', 'replace')


# ---------------------------------------------------------------- signatures

def look_bosa(blob):
    """True if this 256 KiB (or the start of it) is a stock bosa partition."""
    if len(blob) < 0x30 or blob[:2] != b'\xaa\x55':
        return False
    return blob[0x16:0x1c] == b'ECONET'


def look_ri(blob):
    """True if this 256 KiB looks like a stock ri partition."""
    if len(blob) < 0x44:
        return False
    if blob[MODEL_OFF:MODEL_OFF + 7] == b'XG-040G':
        return True
    # GPON vendor prefix seen on Nokia units; keep as a weaker fallback
    return blob[:6] == b'00NBEL'


def describe_bosa(blob, off=None):
    vendor = ascii_field(blob[0x16:0x26]) if len(blob) >= 0x26 else ''
    chip = ascii_field(blob[0x2a:0x3a]) if len(blob) >= 0x3a else ''
    loc = '' if off is None else ' @ 0x%08x' % off
    bits = ['magic aa55' if blob[:2] == b'\xaa\x55' else '无 aa55']
    if vendor:
        bits.append(vendor)
    if chip:
        bits.append(chip)
    bits.append('有效载荷 %d 字节' % used_len(blob))
    print('  bosa%s  %s' % (loc, '，'.join(bits)))


def describe_ri(blob, off=None):
    mac = blob[MAC_OFF:MAC_OFF + 6] if len(blob) >= MAC_OFF + 6 else b''
    model = ascii_field(blob[MODEL_OFF:MODEL_OFF + 14]) if len(blob) >= 0x3e else ''
    serial = ascii_field(blob[:24]) if len(blob) >= 24 else ''
    loc = '' if off is None else ' @ 0x%08x' % off
    bits = []
    if model:
        bits.append(model)
    if serial:
        bits.append('SN %s' % serial)
    if mac_ok(mac):
        bits.append('MAC %s' % fmt_mac(mac))
    else:
        bits.append('0x3e 处不是有效 MAC')
    bits.append('有效载荷 %d 字节' % used_len(blob))
    print('  ri%s  %s' % (loc, '，'.join(bits)))


# ---------------------------------------------------------------- OOB strip

def looks_like_oob(size):
    per = BLOCK // PAGE * (PAGE + OOB)
    def pow2(n):
        return n and not (n & (n - 1))
    if size % per:
        return False
    nblk = size // per
    return pow2(nblk) and not (size % BLOCK == 0 and pow2(size // BLOCK))


def strip_oob(src):
    """Drop 128-byte OOB after every 2048-byte page. Returns a bytes object."""
    out = bytearray()
    stride = PAGE + OOB
    for i in range(0, len(src) - PAGE + 1, stride):
        out += src[i:i + PAGE]
    return bytes(out)


# ---------------------------------------------------------------- UBI

def parse_vtbl(f, off, data_off):
    names = {}
    tbl = off + data_off
    for r in range(128):
        rec = bytes(f[tbl + r * 172:tbl + (r + 1) * 172])
        if len(rec) < 172:
            break
        reserved = struct.unpack('>I', rec[:4])[0]
        if not reserved:
            continue
        nl = struct.unpack('>H', rec[14:16])[0]
        name = rec[16:16 + min(nl, 127)].decode('utf-8', 'replace')
        names[r] = (name, reserved)
    return names


def ubi_scan(f):
    """vol name -> list of (lnum, ec, peb_off, data_off); plus vtbl names."""
    pebs = {}          # vol_id -> [(lnum, ec, off, data_off)]
    names = {}
    n = 0
    for off in range(0, len(f) - BLOCK + 1, BLOCK):
        if f[off:off + 4] != b'UBI#':
            continue
        n += 1
        vid_off, data_off = struct.unpack('>II', f[off + 16:off + 24])
        if vid_off >= BLOCK or data_off >= BLOCK:
            continue
        try:
            ec = struct.unpack('>Q', f[off + 8:off + 16])[0]
        except struct.error:
            ec = 0
        vid = f[off + vid_off:off + vid_off + 16]
        if vid[:4] != b'UBI!':
            continue
        vol_id, lnum = struct.unpack('>II', vid[8:16])
        pebs.setdefault(vol_id, []).append((lnum, ec, off, data_off))
        if vol_id == UBI_VTBL and not names:
            names = parse_vtbl(f, off, data_off)
    by_name = {}
    for vid, (name, _res) in names.items():
        by_name[name] = pebs.get(vid, [])
    return n, names, by_name


def ubi_read(f, pebs, size):
    """Rebuild volume contents from PEBs, taking the highest-EC copy per LEB."""
    best = {}
    for lnum, ec, off, data_off in pebs:
        prev = best.get(lnum)
        if prev is None or ec >= prev[0]:
            best[lnum] = (ec, off, data_off)
    if not best:
        return None
    chunks = []
    for lnum in range(max(best) + 1):
        if lnum not in best:
            # missing LEB: pad one LEB of 0xff using a neighbour's data_off
            data_off = next(iter(best.values()))[2]
            chunks.append(b'\xff' * (BLOCK - data_off))
            continue
        _ec, off, data_off = best[lnum]
        chunks.append(bytes(f[off + data_off:off + BLOCK]))
    data = b''.join(chunks)
    if len(data) < size:
        data += b'\xff' * (size - len(data))
    return data[:size]


# ---------------------------------------------------------------- search

def stock_at(f, off):
    if off < 0 or off + PART_SIZE > len(f):
        return None
    return bytes(f[off:off + PART_SIZE])


def find_aligned(f, pred, inner_off=0):
    """pred(blob) on each eraseblock-aligned window of PART_SIZE."""
    hits = []
    last = len(f) - PART_SIZE + 1
    for off in range(0, last, BLOCK):
        blob = f[off:off + PART_SIZE]
        if pred(blob):
            hits.append(off)
    return hits


def classify_off(f, off, kind):
    blob = stock_at(f, off)
    if blob is None:
        return '越界'
    if kind == 'bosa' and look_bosa(blob):
        return '原厂 bosa'
    if kind == 'ri' and look_ri(blob):
        return '原厂 ri'
    if blob[:4] == b'UBI#':
        return 'UBI 头'
    if uniform(blob[:BLOCK]) and blob[0] == 0xff:
        return '全 FF'
    if uniform(blob[:BLOCK]) and blob[0] == 0:
        return '全 00'
    return '数据'


# ---------------------------------------------------------------- output

def write_out(path, data, force):
    if os.path.exists(path) and not force:
        die('%s 已存在，加 --force 覆盖' % path)
    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent)
    with open(path, 'wb') as out:
        out.write(data)
    print('已写出 %s（0x%x 字节）' % (path, len(data)))


def decide_paths(a):
    """Return (bosa_path, ri_path), either may be None if that part is skipped."""
    want_bosa = a.bosa or a.output
    want_ri = a.ri or a.output
    if not (want_bosa or want_ri or a.output):
        return None, None
    bosa_path = a.bosa
    ri_path = a.ri
    if a.output:
        out = a.output
        if (os.path.isdir(out) or out.endswith(os.sep) or out.endswith('/')
                or (not a.bosa and not a.ri and not os.path.splitext(out)[1])):
            os.makedirs(out, exist_ok=True)
            bosa_path = bosa_path or os.path.join(out, 'bosa.bin')
            ri_path = ri_path or os.path.join(out, 'ri.bin')
        else:
            die('-o 请给目录（会写入 bosa.bin / ri.bin）；单文件用 --bosa / --ri')
    return bosa_path, ri_path


def pick_source(label, stock_off, hits, ubi_blob, f, forced):
    """Choose one 256 KiB blob. Preference: --offset, stock, unique hit, UBI."""
    if forced is not None:
        blob = stock_at(f, forced)
        if blob is None:
            die('%s --%s-off 0x%x 超出文件' % (label, label, forced))
        return blob, forced, '手动偏移'
    at_stock = stock_at(f, stock_off)
    if at_stock is not None:
        ok = look_bosa(at_stock) if label == 'bosa' else look_ri(at_stock)
        if ok:
            return at_stock, stock_off, '原厂偏移'
    uniq = []
    for off in hits:
        blob = stock_at(f, off)
        if blob is None:
            continue
        # skip the stock offset if we already rejected it as empty/UBI
        uniq.append((off, blob))
    if len(uniq) == 1:
        off, blob = uniq[0]
        how = '内容搜索'
        if off == stock_off:
            how = '原厂偏移'
        return blob, off, how
    if len(uniq) > 1:
        same = all(b == uniq[0][1] for _, b in uniq[1:])
        print('  %s 找到 %d 处：' % (label, len(uniq)))
        for off, blob in uniq:
            if label == 'bosa':
                describe_bosa(blob, off)
            else:
                describe_ri(blob, off)
        if same:
            print('  这 %d 处内容相同，用第一处。' % len(uniq))
            return uniq[0][1], uniq[0][0], '内容搜索（重复拷贝）'
        die('多处 %s 内容不同，用 --%s-off 指定' % (label, label), 3)
    if ubi_blob is not None:
        return ubi_blob, None, 'UBI 卷'
    return None, None, None


def main():
    global SHOW_MAC
    ap = argparse.ArgumentParser(
        description='从 Nokia XG-040G-MD/MF/TF 整片备份里取出原厂 bosa（光模块校准）'
                    '和 ri（MAC / 序列号），各 256 KiB。')
    ap.add_argument('backup', help='整片备份（不含 OOB；带 OOB 的编程器转储会自动剥掉）')
    ap.add_argument('-o', '--output', help='输出目录，写入 bosa.bin 和 ri.bin')
    ap.add_argument('--bosa', help='bosa 输出文件')
    ap.add_argument('--ri', help='ri 输出文件')
    ap.add_argument('-f', '--force', action='store_true', help='输出文件已存在时覆盖')
    ap.add_argument('--bosa-off', type=num, help='不搜索，直接把这个偏移当 bosa 开头')
    ap.add_argument('--ri-off', type=num, help='不搜索，直接把这个偏移当 ri 开头')
    ap.add_argument('--show-mac', action='store_true',
                    help='完整显示 MAC（默认打码中间两字节，方便贴日志）')
    a = ap.parse_args()
    SHOW_MAC = a.show_mac

    for off, name in ((a.bosa_off, 'bosa'), (a.ri_off, 'ri')):
        if off is not None and off % BLOCK:
            die('0x%x 不在 128 KiB 擦除块边界上' % off)

    size = os.path.getsize(a.backup)
    if size < PART_SIZE:
        die('%s 只有 %d 字节，比一个分区（0x%x）还小' % (a.backup, size, PART_SIZE))

    with open(a.backup, 'rb') as fp:
        raw = mmap.mmap(fp.fileno(), 0, access=mmap.ACCESS_READ)
        own = None
        if looks_like_oob(size):
            print('文件大小 0x%x 像带 OOB 的编程器转储，按 2048+128 剥掉 OOB 再搜'
                  % size)
            own = strip_oob(raw)
            raw.close()
            f = own
        else:
            f = raw
            if size % BLOCK:
                print('注意: 文件大小 0x%x 不是 128 KiB 的整数倍，末尾不完整的块不参与搜索'
                      % size)
            elif size not in (0x10000000, 0xeba0000, PART_SIZE, PART_SIZE * 2):
                print('注意: 文件 %d MiB，不是 256 MiB 整片或 235.625 MiB 的 all_flash；'
                      '偏移按文件开头算' % (size >> 20))

        n_ubi, vtbl, vols = ubi_scan(f)
        total_blk = len(f) // BLOCK
        if n_ubi:
            names = '、'.join(n for n, _ in vtbl.values()) or '（读不到卷表）'
            print('UBI：%d/%d 块有头，卷：%s' % (n_ubi, total_blk, names))

        bosa_hits = find_aligned(f, look_bosa) if a.bosa_off is None else []
        ri_hits = find_aligned(f, look_ri) if a.ri_off is None else []

        print('原厂偏移：bosa %s，ri %s' % (
            classify_off(f, BOSA_OFF, 'bosa'),
            classify_off(f, RI_OFF, 'ri')))

        ubi_bosa = ubi_read(f, vols['bosa'], PART_SIZE) if 'bosa' in vols else None
        ubi_ri = ubi_read(f, vols['ri'], PART_SIZE) if 'ri' in vols else None
        if ubi_bosa is not None and not look_bosa(ubi_bosa):
            # volume exists but empty / not stock content
            if uniform(ubi_bosa):
                ubi_bosa = None
        if ubi_ri is not None and not look_ri(ubi_ri) and not mac_ok(
                ubi_ri[MAC_OFF:MAC_OFF + 6]):
            if uniform(ubi_ri):
                ubi_ri = None

        bosa, bosa_off, bosa_how = pick_source(
            'bosa', BOSA_OFF, bosa_hits, ubi_bosa, f, a.bosa_off)
        ri, ri_off, ri_how = pick_source(
            'ri', RI_OFF, ri_hits, ubi_ri, f, a.ri_off)

        if bosa is None and ri is None:
            print('没有找到 bosa 或 ri。')
            if total_blk and n_ubi * 10 >= total_blk * 9:
                print('这份备份几乎全是 UBI。原厂 bosa/ri 是 UBI 之外的裸分区，')
                print('挂载覆盖整片的 ubi 分区时会被擦掉。要找转换之前做的备份；')
                print('若已经转存过，用网页 U-Boot「备份下载」直接导出 bosa / ri 卷。')
            sys.exit(2)

        if bosa is not None:
            print('bosa 来源：%s' % bosa_how)
            describe_bosa(bosa, bosa_off)
        else:
            print('bosa 未找到')
        if ri is not None:
            print('ri 来源：%s' % ri_how)
            describe_ri(ri, ri_off)
        else:
            print('ri 未找到')

        if bosa is not None and ri is not None and bosa_off is not None \
                and ri_off is not None:
            gap = ri_off - (bosa_off + PART_SIZE)
            if gap == 0:
                pass
            elif gap == BLOCK or gap == -BLOCK:
                print('  ! bosa 与 ri 相邻关系差一块，可能中间有坏块或重复块')
            elif gap != 0:
                print('  ! bosa 与 ri 不相邻（间隔 %+d 字节），确认是同一份出厂数据'
                      % gap)

        bosa_path, ri_path = decide_paths(a)
        if bosa_path is None and ri_path is None:
            print('\n不加 -o / --bosa / --ri 只检查不导出。网页 U-Boot「按卷写入」'
                  '分别选卷 bosa、ri，上传对应的 256 KiB 文件。')
            return
        if bosa_path:
            if bosa is None:
                die('要写 %s 但没找到 bosa' % bosa_path)
            if os.path.abspath(bosa_path) == os.path.abspath(a.backup):
                die('输出文件就是输入的备份')
            write_out(bosa_path, bosa, a.force)
        if ri_path:
            if ri is None:
                die('要写 %s 但没找到 ri' % ri_path)
            if os.path.abspath(ri_path) == os.path.abspath(a.backup):
                die('输出文件就是输入的备份')
            write_out(ri_path, ri, a.force)
        print('在网页 U-Boot「按卷写入」里分别选卷 bosa / ri 上传；重启后串口应有 '
              '"MAC … from ri volume"。')


if __name__ == '__main__':
    main()
