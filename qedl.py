"""qedl - minimal Qualcomm EDL partition reader for Windows (COM port / QDLoader 9008).

  python qedl.py gpt                          list partitions
  python qedl.py read <partition> [file]      read one partition
  python qedl.py readall [dir]                read all partitions (skips userdata) + rawprogram/patch XML
  python qedl.py readsec <lun> <start> <count> <file>   read raw sectors (e.g. GPT: 0 0 6)
  python qedl.py write <partition> <file>     write + verify a partition (asks YES)
  python qedl.py restore [dir]                write back every <name>.img from readall (asks YES)
  python qedl.py erase <partition>            erase a partition (asks YES)
  python qedl.py flash <dir | rawprogram*.xml patch*.xml>   flash QFIL files (asks YES)
  python qedl.py reset [--mode off|edl]       reboot / power off / reboot to EDL
Options: --port COM4  --loader file.bin  --memory auto|ufs|emmc  --skip userdata,system_a
Partitions with the same name on several LUNs are called <name>_lun<N>.
"""
import argparse, glob, html, io, os, re, struct, sys, time
import xml.etree.ElementTree as ET
import serial, serial.tools.list_ports

HERE = os.path.dirname(os.path.abspath(__file__))
CR = chr(13)


class Port:
    """COM port with a pushback buffer, so packets are never lost or mixed."""

    def __init__(self, name):
        self.s = serial.Serial(name, 115200, timeout=1)
        self.buf = bytearray()

    def write(self, data):
        self.s.write(data)

    def _fill(self, timeout):
        self.s.timeout = timeout
        chunk = self.s.read(max(1, self.s.in_waiting))
        self.buf += chunk
        return len(chunk)

    def read(self, n, timeout=5.0):
        while len(self.buf) < n and self._fill(timeout):
            pass
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def read_xml(self, timeout=3.0):
        while b"</data>" not in self.buf and self._fill(timeout):
            pass
        i = self.buf.find(b"</data>")
        i = len(self.buf) if i < 0 else i + 7
        out = bytes(self.buf[:i])
        del self.buf[:i]
        return out.decode("utf-8", "replace")

    def drain(self):
        data = bytes(self.buf)
        self.buf.clear()
        while self._fill(0.3):
            data += bytes(self.buf)
            self.buf.clear()
        return data


# ------------------------------------------------------------------ Sahara
def sahara_pkt(p, timeout=3.0):
    hdr = p.read(8, timeout)
    if len(hdr) < 8:
        return None, b""
    cmd, ln = struct.unpack("<II", hdr)
    return cmd, hdr + p.read(max(ln - 8, 0))


def is_hello(pkt):
    return len(pkt) >= 0x30 and pkt[:8] == struct.pack("<II", 1, 0x30)


def hello_rsp(p, hello, mode):
    version = max(2, struct.unpack("<I", hello[8:12])[0])      # answer with the phone's version
    p.write(struct.pack("<12I", 2, 0x30, version, 1, 0, mode, 1, 2, 3, 4, 5, 6))


def execute(p, cmd):
    """Sahara command-mode request. Returns the data, or None if the phone refuses."""
    p.write(struct.pack("<3I", 0x0D, 0x0C, cmd))
    rcmd, rsp = sahara_pkt(p)
    if rcmd != 0x0E or len(rsp) < 16:
        return None
    p.write(struct.pack("<3I", 0x0F, 0x0C, cmd))
    return p.read(struct.unpack("<I", rsp[12:16])[0])


def device_info(p, hello):
    """Serial, HWID and PK hash (Sahara v2 and v3). Returns (info, new_hello) or (None, None)."""
    hello_rsp(p, hello, 3)                                     # command mode
    if sahara_pkt(p)[0] != 0x0B:                               # CMD_READY
        return None, None
    v3 = struct.unpack("<I", hello[8:12])[0] >= 3
    serial_no, pk = execute(p, 0x01), execute(p, 0x03) or b""
    pk = pk[:32] if pk[32:64] == pk[:32] else pk[:48]          # SHA256 is repeated, SHA384 is not
    if v3:                                                     # chip id v3: msm@36 oem@40 model@42
        cid = execute(p, 0x0A) or b""
        msm, oem, model = struct.unpack("<IHH", cid[36:44]) if len(cid) >= 44 else (0, 0, 0)
        hwid = f"{msm:08x}{oem:04x}{model:04x}"
    else:
        raw = execute(p, 0x02) or bytes(8)
        hwid = f"{struct.unpack('<Q', raw[:8])[0]:016x}"
    info = {"serial": f"{struct.unpack('<I', serial_no[:4])[0]:08x}" if serial_no else "?",
            "hwid": hwid, "pkhash": pk.hex()}
    p.write(struct.pack("<3I", 0x0C, 0x0C, 0))                # back to image transfer mode
    cmd, new_hello = sahara_pkt(p)
    return (info, new_hello) if cmd == 0x01 else (None, None)


def find_loader(hwid, pkhash):
    """Exact HWID + PK hash first, then chip id (first 8 hex digits) + PK hash."""
    files = [f for f in glob.glob(os.path.join(HERE, "Loaders", "**", "*"), recursive=True)
             if os.path.isfile(f)]
    pk = pkhash[:16]
    for match in (lambda n: n.startswith(hwid), lambda n: n.startswith(hwid[:8])):
        for f in files:
            name = os.path.basename(f).lower()
            if pk and match(name) and pk in name:
                return f
    sys.exit(f"No loader for HWID {hwid} PK_HASH {pk} in Loaders folder. Choose one with --loader.")


def reset_sahara(p):
    p.drain()
    p.write(struct.pack("<II", 0x13, 8))                       # phone restarts Sahara, sends HELLO
    cmd, hello = sahara_pkt(p)
    return hello if cmd == 0x01 else None


def sahara_upload(p, hello, loader):
    if struct.unpack("<I", hello[20:24])[0] == 2:
        sys.exit("Phone is in crash-dump (memory debug) mode, not EDL. Reboot it into EDL.")
    info, new_hello = device_info(p, hello)
    if info:
        print(f"Serial 0x{info['serial']}  HWID 0x{info['hwid']}  PK_HASH {info['pkhash']}")
        hello = new_hello
        loader = loader or find_loader(info["hwid"], info["pkhash"])
    else:
        print("Phone did not report its HWID (command mode not supported).")
        hello = reset_sahara(p)
        if not hello:
            sys.exit("Phone not responding. Re-enter EDL (hold Vol+ and Vol-, plug USB).")
        if not loader:
            sys.exit("Choose the loader manually (--loader / Loader button).")
    print("Loader:", os.path.basename(loader))
    data = open(loader, "rb").read()

    hello_rsp(p, hello, 0)
    while True:
        cmd, pkt = sahara_pkt(p, 10)
        if cmd == 0x03:                                        # READ_DATA 32-bit
            _, _, _, off, ln = struct.unpack("<5I", pkt[:20])
        elif cmd == 0x12:                                      # READ_DATA 64-bit
            _, _, _, off, ln = struct.unpack("<IIQQQ", pkt[:32])
        elif cmd == 0x04:                                      # END_TRANSFER
            status = struct.unpack("<I", pkt[12:16])[0]
            if status:
                sys.exit(f"Loader rejected by phone (Sahara status 0x{status:x}). "
                         "Wrong loader for this phone, or the phone needs a signed/authorized loader.")
            p.write(struct.pack("<2I", 0x05, 8))               # DONE
            sahara_pkt(p)
            print("Loader uploaded.")
            time.sleep(0.5)
            return
        elif cmd is None:
            sys.exit("Phone stopped answering during loader upload. Re-enter EDL and try again.")
        else:
            sys.exit(f"Unexpected Sahara packet 0x{cmd:x}")
        p.write(data[off:off + ln].ljust(ln, b"\xff"))          # whole chunk in ONE write


def connect(port, loader):
    """Bring the phone to Firehose mode, whatever state it is in."""
    p = Port(port)
    first = p.drain()
    if is_hello(first):                                        # fresh Sahara HELLO
        sahara_upload(p, first[:0x30], loader)
        return p
    p.write(b'<?xml version="1.0" ?><data><nop /></data>')
    if "<?xml" in p.read_xml(1.0):                             # already in Firehose
        p.drain()
        return p
    hello = reset_sahara(p)
    if not hello:
        sys.exit("Phone not responding. Re-enter EDL (hold Vol+ and Vol-, plug USB).")
    sahara_upload(p, hello, loader)
    return p


# ---------------------------------------------------------------- Firehose
class Compare:
    """File-like sink that checks incoming data against a file (padded with zeros)."""

    def __init__(self, f):
        self.f, self.ok = f, True

    def write(self, chunk):
        self.ok &= self.f.read(len(chunk)).ljust(len(chunk), b"\0") == chunk


class Firehose:
    def __init__(self, p, memory):
        self.p, self.payload, self.log = p, 1048576, ""
        self.found, self.gpt, self.disk, self.logs = [], {}, {}, ""   # gpt: filled by partitions()
        first_ok, rsp = None, ""
        for mem in (["ufs", "emmc"] if memory == "auto" else [memory]):
            rsp = self.configure(mem)
            if 'value="ACK"' not in rsp:
                continue
            first_ok = first_ok or mem
            if memory != "auto" or (self.read_bytes(0, 1, 1) or b"")[:8] == b"EFI PART":
                break                                          # storage really works
        else:
            if not first_ok:
                self.fail("Firehose configure failed.")
            if self.memory != first_ok:
                self.configure(first_ok)
        print("Storage:", self.memory.upper())

    def configure(self, mem):
        self.memory, self.sector = mem, (4096 if mem == "ufs" else 512)
        body = lambda: (f'<configure MemoryName="{mem}" Verbose="0" AlwaysValidate="0" '
                        f'MaxDigestTableSizeInBytes="2048" MaxPayloadSizeToTargetInBytes="{self.payload}" '
                        'ZLPAwareHost="1" SkipStorageInit="0" SkipWrite="0"/>')
        rsp = self.xml(body())
        m = re.search(r'MaxPayloadSizeToTargetInBytes(?:Supported)?="(\d+)"', rsp)
        if 'value="ACK"' not in rsp and m and int(m.group(1)) != self.payload:
            self.payload = int(m.group(1))                     # phone wants another payload size
            rsp = self.xml(body())
            m = re.search(r'MaxPayloadSizeToTargetInBytes="(\d+)"', rsp)
        if 'value="ACK"' in rsp and m:
            self.payload = int(m.group(1))
        return rsp

    def fail(self, msg):
        if re.search(r"auth|sig tag|signature|not allowed|unauthori", self.log, re.I):
            msg += ("\nThis phone/loader requires vendor authentication (e.g. Xiaomi, OPPO, Vivo account auth)."
                    "\nUse a loader that does not need it.")
        sys.exit(msg + ("\nPhone said: " + self.log if self.log else ""))

    def xml(self, body):
        self.p.write(f'<?xml version="1.0" ?><data>{body}</data>'.encode())
        return self.response()

    def response(self):
        logs = []
        for _ in range(500):                                   # collect <log> documents
            doc = self.p.read_xml()
            if not doc:
                break
            logs += [html.unescape(v) for v in re.findall(r'<log value="([^"]*)"', doc)]   # &quot; -> "
            if "<response" in doc:
                self.log, self.logs = " | ".join(logs[-5:]), " | ".join(logs)
                return doc
        self.log, self.logs = " | ".join(logs[-5:]), " | ".join(logs)
        self.fail("No answer from Firehose loader (phone disconnected or loader crashed).")

    def read(self, lun, start, count, out, progress=False):
        rsp = self.xml(f'<read SECTOR_SIZE_IN_BYTES="{self.sector}" num_partition_sectors="{count}" '
                       f'physical_partition_number="{lun}" start_sector="{start}"/>')
        if 'value="ACK"' not in rsp:
            return False
        total = left = count * self.sector
        while left:
            chunk = self.p.read(min(left, 1 << 20), 10)
            if not chunk:                                      # phone sent less than requested
                self.p.drain()
                self.log = "Read timeout: phone sent less data than requested."
                return False
            out.write(chunk)
            left -= len(chunk)
            if progress:
                print(f"{CR}  {(total - left) * 100 // total}%", end="", flush=True)
        self.p.read_xml()                             # final ACK
        return True

    def read_file(self, lun, start, count, path, progress=False):
        """Read sectors into a file. A failed read leaves no (partial) file behind."""
        with open(path, "wb") as f:
            ok = self.read(lun, start, count, f, progress)
        if not ok:
            os.remove(path)
        return ok

    def program(self, lun, start, sectors, data, name="", done=0, total=0):
        """Write `sectors` sectors from `data` (iterator of bytes, exactly sectors*S long).
        done/total: bytes already written / of the whole job, for the % shown."""
        size = sectors * self.sector
        total = total or size
        rsp = self.xml(f'<program SECTOR_SIZE_IN_BYTES="{self.sector}" num_partition_sectors="{sectors}" '
                       f'physical_partition_number="{lun}" start_sector="{start}" filename="{html.escape(name)}"/>')
        if 'value="ACK"' not in rsp:
            self.fail(f"Write refused by phone ({name or 'sector'} {start}, LUN {lun}).")
        buf, left = bytearray(), size
        for chunk in data:
            buf += chunk
            while left and len(buf) >= min(left, self.payload):
                n = min(left, self.payload)           # full payload chunks, like QFIL
                self.p.write(bytes(buf[:n]))
                del buf[:n]
                left -= n
                print(f"{CR}  {(done + size - left) * 100 // total}%", end="", flush=True)
        if left:
            sys.exit(f"Image data for {name} is shorter than expected.")
        rsp = self.response()
        if 'value="ACK"' not in rsp:
            self.fail(f"Write failed ({name}).")

    def write(self, lun, start, count, path):
        size = os.path.getsize(path)
        sectors = (size + self.sector - 1) // self.sector
        if sectors > count:
            sys.exit(f"File too big: {size} bytes, partition is {count * self.sector} bytes")
        self.program(lun, start, sectors, file_data(path, 0, size, sectors * self.sector), os.path.basename(path))
        print()
        with open(path, "rb") as f:                   # verify: read back and compare
            cmp = Compare(f)
            read_ok = self.read(lun, start, sectors, cmp)
        if not read_ok or not cmp.ok:
            sys.exit("VERIFY FAILED: data on phone differs from " + path)
        print("  verified OK")

    def erase(self, lun, start, count):
        rsp = self.xml(f'<erase SECTOR_SIZE_IN_BYTES="{self.sector}" num_partition_sectors="{count}" '
                       f'physical_partition_number="{lun}" start_sector="{start}"/>')
        if 'value="ACK"' not in rsp:
            self.fail("Erase failed.")

    def read_bytes(self, lun, start, count):
        buf = io.BytesIO()
        return buf.getvalue() if self.read(lun, start, count, buf) else None

    def disk_sectors(self, lun):
        """NUM_DISK_SECTORS of a LUN: from getstorageinfo, else from the backup GPT location."""
        if lun not in self.disk:
            self.xml(f'<getstorageinfo physical_partition_number="{lun}"/>')
            m = re.search(r'total_blocks\W*(\d+)|Total Logical Blocks\W*(0x[0-9a-fA-F]+)', self.logs)
            n = (int(m.group(1)) if m.group(1) else int(m.group(2), 16)) if m else 0
            if not n:
                hdr = self.read_bytes(lun, 1, 1) or b""
                n = struct.unpack("<Q", hdr[32:40])[0] + 1 if hdr[:8] == b"EFI PART" else 0
            if not n:
                self.fail(f"Cannot get the size of LUN {lun} (needed for NUM_DISK_SECTORS).")
            self.disk[lun] = n
        return self.disk[lun]

    def sector_expr(self, expr, lun):
        """start_sector from rawprogram XML: a number or e.g. 'NUM_DISK_SECTORS-5.'"""
        if "NUM_DISK_SECTORS" in expr:
            expr = expr.replace("NUM_DISK_SECTORS", str(self.disk_sectors(lun)))
        return int(eval(check_expr(expr)))                 # only digits and + - * / ( )

    def lun_count(self):
        if self.memory != "ufs":
            return 1
        rsp = self.xml('<getstorageinfo physical_partition_number="0"/>')
        m = re.search(r'num_physical\W*(\d+)', self.logs + rsp)
        return int(m.group(1)) if m and 0 < int(m.group(1)) <= 8 else 8

    def partitions(self):
        """[(name, lun, first_sector, sector_count)] from the GPT of every LUN."""
        parts, self.gpt = [], {}
        for lun in range(self.lun_count()):
            hdr = self.read_bytes(lun, 1, 1)
            if hdr is None and lun > 0:
                break                                          # LUN does not exist (LUNs have no gaps)
            if not hdr or hdr[:8] != b"EFI PART":
                continue
            hsize = struct.unpack("<I", hdr[12:16])[0]
            alt, _, last_usable = struct.unpack("<QQQ", hdr[32:56])
            lba, num, size = struct.unpack("<QII", hdr[72:88])
            if size < 128 or not 0 < num * size <= 1 << 22:
                continue                                       # corrupt header
            gpt = self.gpt[lun] = {"lba": lba, "num": num, "size": size, "alt": alt,
                                   "last": last_usable, "hsize": hsize, "grow": None}
            tbl = self.read_bytes(lun, lba, (num * size + self.sector - 1) // self.sector) or b""
            for i in range(num):
                e = tbl[i * size:i * size + 128]
                if len(e) < 128 or e[:16] == bytes(16):
                    continue
                first, last = struct.unpack("<QQ", e[32:48])
                name = e[56:128].decode("utf-16le", "replace").split("\0")[0].strip()
                if last >= first:
                    parts.append((name, lun, first, last - first + 1))
                    if last == last_usable:
                        gpt["grow"] = (i, name)                # last partition fills the disk
        if not parts:
            print("No partition table found." + (" Phone said: " + self.log if self.log else ""))
        self.found = parts
        return parts


def keyed(parts):
    """Give every partition a unique, file-safe name: duplicates get _lunN, empty names get partN."""
    names = [n for n, *_ in parts]
    out, used = [], set()
    for i, (name, lun, first, count) in enumerate(parts):
        key = re.sub(r"[^\w.-]", "_", name) or f"part{i}"
        if name and names.count(name) > 1:
            key += f"_lun{lun}"
        base, n = key, 2
        while key in used:
            key, n = f"{base}_{n}", n + 1
        used.add(key)
        out.append((key, lun, first, count))
    return out


def flash_xml(fh, outdir):
    """QFIL flash files for a dump folder, one set per LUN: rawprogram<N>.xml, patch<N>.xml,
    gpt_main<N>.bin, gpt_backup<N>.bin. Partitions without a .img in the folder get filename=""."""
    S, saved = fh.sector, []
    clean = lambda s: html.escape("".join(c for c in s if c >= " "))
    prog = lambda lun, label, fname, start, count, byte: (
        f'  <program SECTOR_SIZE_IN_BYTES="{S}" file_sector_offset="0" filename="{fname}" label="{label}" '
        f'num_partition_sectors="{count}" partofsingleimage="false" physical_partition_number="{lun}" '
        f'readbackverify="false" size_in_KB="{count * S / 1024:.1f}" sparse="false" '
        f'start_byte_hex="{byte}" start_sector="{start}"/>')
    rows = {lun: [] for lun in fh.gpt}
    for (name, lun, first, count), (key, *_) in zip(fh.found, keyed(fh.found)):
        img = key + ".img" if os.path.isfile(os.path.join(outdir, key + ".img")) else ""
        rows[lun].append(prog(lun, clean(name), img, first, count, hex(first * S)))

    for lun, g in fh.gpt.items():
        E, alt, lu = (g["num"] * g["size"] + S - 1) // S, g["alt"], g["last"]   # E = partition array sectors
        if alt <= lu:
            print(f"LUN {lun}: backup GPT location is invalid, no flash XML.")
            continue
        n = lambda v: f"NUM_DISK_SECTORS-{alt + 1 - v}."                       # backup header = last sector
        fm, fb = f"gpt_main{lun}.bin", f"gpt_backup{lun}.bin"
        fm = fm if fh.read_file(lun, 0, g["lba"] + E, os.path.join(outdir, fm)) else ""
        fb = fb if fh.read_file(lun, alt - E, E + 1, os.path.join(outdir, fb)) else ""
        rows[lun] += [prog(lun, "PrimaryGPT", fm, 0, g["lba"] + E, "0x0"),
                      prog(lun, "BackupGPT", fb, n(alt - E), E + 1, f"({S}*NUM_DISK_SECTORS)-{(E + 1) * S}.")]

        hdr, bhdr, barr, last, arr = "1", n(alt), n(alt - E), n(lu), g["num"] * g["size"]
        p = []
        if g["grow"]:                                  # last partition follows the disk size
            i, name = g["grow"]
            off, what = i * g["size"], f"Update last partition {i} '{clean(name)}' with actual size in"
            p += [(g["lba"] + off // S, off % S + 40, 8, last, what + " Primary Header."),
                  (n(alt - E + off // S), off % S + 40, 8, last, what + " Backup Header.")]
        p += [(hdr, 48, 8, last, "Update Primary Header with LastUseableLBA."),
              (bhdr, 48, 8, last, "Update Backup Header with LastUseableLBA."),
              (hdr, 32, 8, bhdr, "Update Primary Header with BackupGPT Header Location."),
              (bhdr, 24, 8, bhdr, "Update Backup Header with CurrentLBA."),
              (bhdr, 72, 8, barr, "Update Backup Header with Partition Array Location."),
              (hdr, 88, 4, f"CRC32({g['lba']},{arr})", "Update Primary Header with CRC of Partition Array."),
              (bhdr, 88, 4, f"CRC32({barr},{arr})", "Update Backup Header with CRC of Partition Array."),
              (hdr, 16, 4, "0", "Zero Out Header CRC in Primary Header."),
              (hdr, 16, 4, f"CRC32(1,{g['hsize']})", "Update Primary Header with CRC of Primary Header."),
              (bhdr, 16, 4, "0", "Zero Out Header CRC in Backup Header."),
              (bhdr, 16, 4, f"CRC32({bhdr},{g['hsize']})", "Update Backup Header with CRC of Backup Header.")]
        patches = [f'  <patch SECTOR_SIZE_IN_BYTES="{S}" byte_offset="{o}" filename="DISK" '
                   f'physical_partition_number="{lun}" size_in_bytes="{b}" start_sector="{s}" '
                   f'value="{v}" what="{w}"/>' for s, o, b, v, w in p]

        for fname, root, lines in ((f"rawprogram{lun}.xml", "data", rows[lun]),
                                   (f"patch{lun}.xml", "patches", patches)):
            with open(os.path.join(outdir, fname), "w", encoding="utf-8") as f:
                f.write(f'<?xml version="1.0" ?>\n<{root}>\n  <!--Generated by qedl from the phone GPT-->\n'
                        + "\n".join(lines) + f"\n</{root}>\n")
            saved.append(fname)
    if saved:
        print("Flash files (QFIL):", ", ".join(saved))


# ------------------------------------------------- Flash rawprogram / patch XML
SPARSE = struct.pack("<I", 0xED26FF3A)                         # Android sparse image magic


def check_expr(expr):
    """Sector values may only hold digits and + - * / ( ) ('.' marks decimal in Qualcomm XML)."""
    e = expr.replace(".", "").strip()
    if not re.fullmatch(r"[\d\s+\-*/()]+", e):
        sys.exit(f"Bad sector value in XML: {expr}")
    return e


def file_data(path, offset, length, total):
    """`length` bytes of a file from `offset`, padded with zeros up to `total` bytes."""
    with open(path, "rb") as f:
        f.seek(offset)
        while length > 0:
            chunk = f.read(min(length, 1 << 20))
            if not chunk:
                break
            length -= len(chunk)
            total -= len(chunk)
            yield chunk
    yield bytes(total)


def fill_data(pattern, total):
    block = pattern * (1 << 18)                                # 1 MiB
    while total > 0:
        yield block[:total]
        total -= len(block)


def sparse_ops(path, S):
    """Android sparse image -> ([(sector_offset, sectors, data_fn)], unpacked size). DONT_CARE is skipped."""
    ops, pos, fsize = [], 0, os.path.getsize(path)
    with open(path, "rb") as f:
        _, _, _, fhdr, chdr, blk, blocks, chunks = struct.unpack("<IHHHHIII", f.read(24))
        if blk % S:
            sys.exit(f"{path}: sparse block size {blk} does not match sector size {S}.")
        f.seek(fhdr)
        for _ in range(chunks):
            hdr = f.read(12)
            if len(hdr) < 12:
                sys.exit(f"{path}: sparse image is truncated.")
            ctype, _, nblk, size = struct.unpack("<HHII", hdr)
            at, n = f.tell() - 12 + chdr, nblk * blk                 # data offset, unpacked bytes
            if ctype == 0xCAC1:                                    # RAW
                if at + n > fsize:
                    sys.exit(f"{path}: sparse image is truncated.")
                ops.append((pos * blk // S, n // S, lambda o=at, n=n: file_data(path, o, n, n)))
            elif ctype == 0xCAC2:                                  # FILL
                f.seek(at)
                ops.append((pos * blk // S, n // S, lambda p=f.read(4), n=n: fill_data(p, n)))
            elif ctype not in (0xCAC3, 0xCAC4):                    # DONT_CARE, CRC32
                sys.exit(f"{path}: bad sparse chunk type 0x{ctype:x}.")
            f.seek(at - chdr + size)
            pos += nblk
    return ops, blocks * blk


def find_flash_xml(folder, depth=2):
    """rawprogramN.xml / patchN.xml in a folder or its subfolders (e.g. firmware\\images, backup\\lun0).
    The first folder level that has any is used. Two files with the same name = two firmwares: error."""
    folder = os.path.abspath(folder)
    for level in range(depth + 1):
        found = []
        for root, dirs, names in os.walk(folder):
            rel = os.path.relpath(root, folder)
            if (0 if rel == "." else rel.count(os.sep) + 1) == level:
                dirs[:] = []                                       # do not go deeper than this level
                found += [os.path.join(root, n) for n in names
                          if re.fullmatch(r"(rawprogram|patch)\d+\.xml", n, re.I)]
        if found:
            seen = {}
            for f in found:
                seen.setdefault(os.path.basename(f).lower(), []).append(f)
            twice = [v for v in seen.values() if len(v) > 1]
            if twice:
                sys.exit("More than one firmware in this folder, choose the right subfolder:\n"
                         + "\n".join(f"  {p}" for v in twice for p in v))
            return sorted(found, key=lambda f: (os.path.basename(f).lower().startswith("patch"), f.lower()))
    return []


def flash_files(args):
    """Folders -> their rawprogramN.xml / patchN.xml. Wildcards are expanded here (cmd.exe does not)."""
    files = []
    for x in args or ["."]:
        if os.path.isdir(x):
            files += find_flash_xml(x) or sys.exit(f"No rawprogramN.xml / patchN.xml in {x} or its subfolders.")
        else:
            files += sorted(glob.glob(x)) or [x]
    return files


def flash_plan(xml_files, S):
    """Check rawprogram/patch files BEFORE anything is written. Returns (writes, patches),
    writes = [(label, lun, start_sector_expr, sector_offset, sectors, data_fn)]."""
    writes, patches = [], []
    order = lambda f: (int(m.group(1)) if (m := re.search(r"(\d+)\.xml$", f, re.I)) else 1 << 30, f)
    for xf in sorted(xml_files, key=order):           # rawprogram0, 1, 2 ... like MiFlash
        try:
            root = ET.parse(xf).getroot()
        except (OSError, ET.ParseError) as e:
            sys.exit(f"Cannot read {xf}: {e}")
        folder = os.path.dirname(os.path.abspath(xf))
        pieces = {e.get("filename") for e in root                # files written in several pieces
                  if e.tag == "program" and int(check_expr(e.get("file_sector_offset") or "0"))}
        for e in root:
            if e.tag not in ("program", "patch"):
                continue
            if int(e.get("SECTOR_SIZE_IN_BYTES", S)) != S:
                sys.exit(f"{os.path.basename(xf)} is for {e.get('SECTOR_SIZE_IN_BYTES')}-byte sectors, this phone "
                         f"uses {S} ({'UFS' if S == 4096 else 'eMMC'}). These files are not for this phone.")
            start = e.get("start_sector", "0")
            check_expr(start.replace("NUM_DISK_SECTORS", "1"))
            fname, label = e.get("filename", ""), e.get("label", "")
            if e.tag == "patch":
                if fname.upper() == "DISK":                    # patches for files are not for the phone
                    patches.append(ET.tostring(e, encoding="unicode").strip())
                continue
            if not fname:
                continue                                       # filename="" means: leave this one alone
            path = os.path.join(folder, fname)
            if not os.path.isfile(path):
                sys.exit(f"File not found for '{label}': {path}")
            lun = int(e.get("physical_partition_number", "0"))
            num = int(check_expr(e.get("num_partition_sectors") or "0"))
            off = int(check_expr(e.get("file_sector_offset") or "0")) * S
            size = os.path.getsize(path) - off
            with open(path, "rb") as f:
                f.seek(off)
                sparse = off == 0 and f.read(4) == SPARSE
            if sparse:
                ops, full = sparse_ops(path, S)
            else:
                length = min(size, num * S) if num and fname in pieces else size
                if length < 0:
                    sys.exit(f"file_sector_offset is past the end of {path}")
                ops, full = [(0, (length + S - 1) // S,
                              lambda p=path, o=off, n=length: file_data(p, o, n, (n + S - 1) // S * S))], length
            if num and full > num * S:
                sys.exit(f"Image for '{label}' is bigger than the partition: {path}")
            writes += [(label or fname, lun, start, sec, cnt, fn) for sec, cnt, fn in ops if cnt]
    if not writes and not patches:
        sys.exit("Nothing to flash: no <program> with a filename and no DISK <patch> in the selected files.")
    return writes, patches


def flash_summary(writes, patches, S):
    labels = list(dict.fromkeys(w[0] for w in writes))
    text = f"{len(labels)} partitions, {sum(w[4] for w in writes) * S / 1048576:.1f} MiB, {len(patches)} patches"
    if {"PrimaryGPT", "BackupGPT"} & set(labels):
        text += ". The partition table (GPT) will be replaced"
    return labels, text


def boot_lun(fh, writes):
    """UFS boot LUN to select after flashing xbl, like MiFlash / QFIL --setactivepartition (1 = LUN 1)."""
    if fh.memory != "ufs":
        return None
    luns = {w[1] for w in writes if w[0].lower().startswith("xbl") and w[1] in (1, 2)}
    return min(luns) if luns else None


def flash(fh, writes, patches):
    """Write every <program>, then send the DISK patches, like Qualcomm fh_loader:
    'NUM_DISK_SECTORS-5.' and CRC32(...) are sent as they are and the PHONE computes them."""
    total, done, last = sum(w[4] for w in writes) * fh.sector or 1, 0, None
    # fh_loader sends start_sector="NUM_DISK_SECTORS-5." unchanged. Only a sparse piece at such a position
    # (never in real firmware) needs the size here, and that is looked up BEFORE anything is written.
    starts = [(fh.sector_expr(w[2], w[1]) + w[3]) if w[3] or "NUM_DISK_SECTORS" not in w[2]
              else w[2].strip() for w in writes]
    lun = boot_lun(fh, writes)
    try:
        if lun is not None:                           # MiFlash sends this before writing
            rsp = fh.xml(f'<setbootablestoragedrive value="{lun}"/>')
            print(f"Boot LUN set to {lun}." if 'value="ACK"' in rsp
                  else f"Warning: phone refused boot LUN {lun}. {fh.log}")
        for (label, lun_, _, _, cnt, data), start in zip(writes, starts):
            if label != last:
                print(("\n" if last else "") + f"{label} (LUN {lun_}, sector {start})")
                last = label
            fh.program(lun_, start, cnt, data(), label, done, total)
            done += cnt * fh.sector
        print()
        for x in patches:
            if 'value="ACK"' not in fh.xml(x):
                fh.fail("Patch refused by phone: " + x)
    except (SystemExit, KeyboardInterrupt, OSError) as e:    # OSError includes serial port errors
        note = (f"\n\nFLASH NOT COMPLETE ({done * 100 // total}% written). The phone will probably not boot now. "
                "Fix the problem and flash ALL files again.")
        if isinstance(e, OSError):
            raise type(e)(f"{e}{note}") from None
        raise SystemExit(f"{e or 'Stopped.'}{note}") from None
    print(f"Flash done: {len(dict.fromkeys(w[0] for w in writes))} partitions, {len(patches)} patches.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["gpt", "read", "readall", "readsec", "write", "restore", "erase", "flash", "reset"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--port")
    ap.add_argument("--loader")
    ap.add_argument("--memory", default="auto", choices=["auto", "ufs", "emmc"])
    ap.add_argument("--skip", default="userdata")
    ap.add_argument("--mode", default="reset", choices=["reset", "off", "edl"])
    a = ap.parse_args()

    port = a.port or next((c.device for c in serial.tools.list_ports.comports()
                           if c.vid == 0x05C6 and c.pid == 0x9008), None)
    if not port:
        sys.exit("No Qualcomm HS-USB QDLoader 9008 COM port found.")
    print("Port:", port)
    fh = Firehose(connect(port, a.loader), a.memory)

    if a.cmd == "reset":
        try:
            rsp = fh.xml(f'<power value="{a.mode}"/>')
            if 'value="ACK"' not in rsp:
                sys.exit(f"Phone refused power mode '{a.mode}'. {fh.log}")
        except serial.SerialException:
            pass                                      # phone rebooted and the COM port vanished
        return print(f"Power '{a.mode}' sent.")

    if a.cmd == "readsec":
        if len(a.args) != 4:
            sys.exit("Usage: qedl.py readsec <lun> <start_sector> <count> <file>")
        lun, start, count = map(int, a.args[:3])
        with open(a.args[3], "wb") as f:
            ok = fh.read(lun, start, count, f, progress=True)
        return print(f"{CR}  saved {a.args[3]}" if ok else "Read refused by phone. " + fh.log)

    if a.cmd == "flash":                              # works even when the phone's GPT is broken
        writes, patches = flash_plan(flash_files(a.args), fh.sector)
        labels, summary = flash_summary(writes, patches, fh.sector)
        print("FLASH: " + ", ".join(labels) + f"\n{summary}.")
        if input("Type YES to continue: ") != "YES":
            sys.exit("Cancelled.")
        flash(fh, writes, patches)
        return print("Reboot with: python qedl.py reset")

    parts = keyed(fh.partitions())                    # unique names (duplicates get _lunN)
    table = {name: (lun, first, count) for name, lun, first, count in parts}
    if a.cmd == "gpt":
        for name, lun, first, count in parts:
            print(f"LUN {lun}  {name:20s} start {first:>9}  {count * fh.sector / 1048576:10.2f} MiB")
        return

    if a.cmd in ("write", "erase", "restore"):
        if a.cmd == "write":
            if len(a.args) != 2 or not os.path.isfile(a.args[1]):
                sys.exit("Usage: qedl.py write <partition> <file>")
            jobs = {a.args[0]: a.args[1]}
        elif a.cmd == "erase":
            if len(a.args) != 1:
                sys.exit("Usage: qedl.py erase <partition>")
            jobs = {a.args[0]: None}
        else:
            folder = a.args[0] if a.args else "dump"
            if not os.path.isdir(folder):
                sys.exit("Folder not found: " + folder)
            skip = set(a.skip.split(","))
            jobs = {f[:-4]: os.path.join(folder, f) for f in sorted(os.listdir(folder))
                    if f.endswith(".img") and f[:-4] not in skip}
        for name, path in jobs.items():               # check everything BEFORE touching the phone
            if name not in table:
                sys.exit("Partition not found: " + name)
            if path and os.path.getsize(path) > table[name][2] * fh.sector:
                sys.exit(f"File too big for {name}: {path}")
        print(f"{a.cmd.upper()}: " + ", ".join(jobs))
        if input("Type YES to continue: ") != "YES":
            sys.exit("Cancelled.")
        for name, path in jobs.items():
            lun, first, count = table[name]
            print(f"{name} (LUN {lun})")
            fh.erase(lun, first, count) if path is None else fh.write(lun, first, count, path)
        return print("Done.")

    if a.cmd == "read":
        if not a.args:
            sys.exit("Usage: qedl.py read <partition> [file]")
        wanted = {a.args[0]: a.args[1] if len(a.args) > 1 else a.args[0] + ".img"}
    else:
        outdir = a.args[0] if a.args else "dump"
        os.makedirs(outdir, exist_ok=True)
        skip = set(a.skip.split(","))
        wanted = {n: os.path.join(outdir, n + ".img") for n, *_ in parts if n not in skip}

    for name, lun, first, count in parts:
        if name in wanted:
            path = wanted.pop(name)
            print(f"{name} (LUN {lun}, {count * fh.sector // 1024} KiB) -> {path}")
            ok = fh.read_file(lun, first, count, path, progress=True)
            print() if ok else print("  refused by phone. " + fh.log)
    for missing in wanted:
        print("Partition not found:", missing)
    if a.cmd == "readall":
        flash_xml(fh, outdir)


if __name__ == "__main__":
    try:
        main()
    except serial.SerialException as e:
        sys.exit(f"COM port error: {e}\nIs the port used by another program, or was the phone unplugged?")
    except KeyboardInterrupt:
        sys.exit("Stopped.")
