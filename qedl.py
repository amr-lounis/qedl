"""qedl - minimal Qualcomm EDL partition reader for Windows (COM port / QDLoader 9008).

  python qedl.py gpt                          list partitions
  python qedl.py read <partition> [file]      read one partition
  python qedl.py readall [dir]                read all partitions (skips userdata)
  python qedl.py readsec <lun> <start> <count> <file>   read raw sectors (e.g. GPT: 0 0 6)
  python qedl.py write <partition> <file>     write + verify a partition (asks YES)
  python qedl.py restore [dir]                write back every <name>.img from readall (asks YES)
  python qedl.py erase <partition>            erase a partition (asks YES)
  python qedl.py reset [--mode off|edl]       reboot / power off / reboot to EDL
Options: --port COM4  --loader file.bin  --memory ufs|emmc  --skip userdata,system_a
"""
import argparse, glob, io, os, re, struct, sys, time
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
    return cmd, hdr + p.read(ln - 8)


def hello_rsp(p, mode):
    p.write(struct.pack("<12I", 2, 0x30, 2, 1, 0, mode, 1, 2, 3, 4, 5, 6))


def execute(p, cmd):
    p.write(struct.pack("<3I", 0x0D, 0x0C, cmd))
    _, rsp = sahara_pkt(p)
    size = struct.unpack("<I", rsp[12:16])[0]
    p.write(struct.pack("<3I", 0x0F, 0x0C, cmd))
    return p.read(size)


def find_loader(hwid, pkhash):
    for f in glob.glob(os.path.join(HERE, "Loaders", "**", "*"), recursive=True):
        name = os.path.basename(f).lower()
        if name.startswith(hwid) and pkhash[:16] in name:
            return f
    sys.exit(f"No loader for HWID {hwid} PK_HASH {pkhash[:16]} in Loaders folder, use --loader")


def sahara_upload(p, loader):
    hello_rsp(p, 3)                                   # command mode: read device info
    sahara_pkt(p)                                     # CMD_READY
    serial_no = struct.unpack("<I", execute(p, 0x01)[:4])[0]
    hwid = struct.unpack("<Q", execute(p, 0x02)[:8])[0]
    pkhash = execute(p, 0x03)[:32].hex()
    print(f"Serial 0x{serial_no:08x}  HWID 0x{hwid:016x}  PK_HASH {pkhash}")
    loader = loader or find_loader(f"{hwid:016x}", pkhash)
    print("Loader:", os.path.basename(loader))
    data = open(loader, "rb").read()

    p.write(struct.pack("<3I", 0x0C, 0x0C, 0))        # switch to image transfer mode
    sahara_pkt(p)                                     # new HELLO
    hello_rsp(p, 0)
    while True:
        cmd, pkt = sahara_pkt(p, 10)
        if cmd == 0x03:                               # READ_DATA 32-bit
            _, _, _, off, ln = struct.unpack("<5I", pkt[:20])
        elif cmd == 0x12:                             # READ_DATA 64-bit
            _, _, _, off, ln = struct.unpack("<IIQQQ", pkt[:32])
        elif cmd == 0x04:                             # END_TRANSFER
            status = struct.unpack("<I", pkt[12:16])[0]
            if status:
                sys.exit(f"Loader rejected, Sahara status 0x{status:x}")
            p.write(struct.pack("<2I", 0x05, 8))      # DONE
            sahara_pkt(p)
            print("Loader uploaded.")
            time.sleep(0.5)
            return
        else:
            sys.exit(f"Unexpected Sahara packet {cmd}")
        p.write(data[off:off + ln].ljust(ln, b"\xff"))  # whole chunk in ONE write


def connect(port, loader):
    """Bring the phone to Firehose mode, whatever state it is in."""
    p = Port(port)
    if p.drain()[:8] == struct.pack("<II", 1, 0x30):  # fresh Sahara HELLO
        sahara_upload(p, loader)
        return p
    p.write(b'<?xml version="1.0" ?><data><nop /></data>')
    if "<?xml" in p.read_xml(1.0):                    # already in Firehose
        p.drain()
        return p
    p.drain()
    p.write(struct.pack("<II", 0x13, 8))              # Sahara reset -> phone resends HELLO
    if sahara_pkt(p)[0] != 0x01:
        sys.exit("Phone not responding. Re-enter EDL (hold Vol+ and Vol-, plug USB).")
    sahara_upload(p, loader)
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
        self.p = p
        for memory in (["ufs", "emmc"] if memory == "auto" else [memory]):
            rsp = self.xml(f'<configure MemoryName="{memory}" Verbose="0" AlwaysValidate="0" '
                           'MaxDigestTableSizeInBytes="2048" MaxPayloadSizeToTargetInBytes="1048576" '
                           'ZLPAwareHost="1" SkipStorageInit="0" SkipWrite="0"/>')
            if 'value="ACK"' in rsp:
                break
        else:
            sys.exit("Firehose configure failed:\n" + rsp)
        self.memory = memory
        self.sector = 4096 if memory == "ufs" else 512
        print("Storage:", memory.upper())
        m = re.search(r'MaxPayloadSizeToTargetInBytes="(\d+)"', rsp)
        self.payload = int(m.group(1)) if m else 1048576

    def xml(self, body):
        self.p.write(f'<?xml version="1.0" ?><data>{body}</data>'.encode())
        return self.response()

    def response(self):
        for _ in range(500):                          # skip <log> documents
            doc = self.p.read_xml()
            if not doc:
                break
            if "<response" in doc:
                return doc
        sys.exit("No Firehose response")

    def read(self, lun, start, count, out, progress=False):
        rsp = self.xml(f'<read SECTOR_SIZE_IN_BYTES="{self.sector}" num_partition_sectors="{count}" '
                       f'physical_partition_number="{lun}" start_sector="{start}"/>')
        if 'value="ACK"' not in rsp:
            return False
        total = left = count * self.sector
        while left:
            chunk = self.p.read(min(left, 1 << 20), 10)
            if not chunk:
                sys.exit("Read timeout")
            out.write(chunk)
            left -= len(chunk)
            if progress:
                print(f"{CR}  {(total - left) * 100 // total}%", end="", flush=True)
        self.p.read_xml()                             # final ACK
        return True

    def write(self, lun, start, count, path):
        size = os.path.getsize(path)
        sectors = (size + self.sector - 1) // self.sector
        if sectors > count:
            sys.exit(f"File too big: {size} bytes, partition is {count * self.sector} bytes")
        rsp = self.xml(f'<program SECTOR_SIZE_IN_BYTES="{self.sector}" num_partition_sectors="{sectors}" '
                       f'physical_partition_number="{lun}" start_sector="{start}" filename="{os.path.basename(path)}"/>')
        if 'value="ACK"' not in rsp:
            sys.exit("Write refused by phone:\n" + rsp)
        total = left = sectors * self.sector
        with open(path, "rb") as f:
            while left:
                n = min(left, self.payload)
                self.p.write(f.read(n).ljust(n, b"\0"))   # last chunk padded to full sector
                left -= n
                print(f"{CR}  {(total - left) * 100 // total}%", end="", flush=True)
        print()
        rsp = self.response()
        if 'value="ACK"' not in rsp:
            sys.exit("Write failed:\n" + rsp)
        with open(path, "rb") as f:                   # verify: read back and compare
            cmp = Compare(f)
            self.read(lun, start, sectors, cmp)
        if not cmp.ok:
            sys.exit("VERIFY FAILED: data on phone differs from " + path)
        print("  verified OK")

    def erase(self, lun, start, count):
        rsp = self.xml(f'<erase SECTOR_SIZE_IN_BYTES="{self.sector}" num_partition_sectors="{count}" '
                       f'physical_partition_number="{lun}" start_sector="{start}"/>')
        if 'value="ACK"' not in rsp:
            sys.exit("Erase failed:\n" + rsp)

    def read_bytes(self, lun, start, count):
        buf = io.BytesIO()
        return buf.getvalue() if self.read(lun, start, count, buf) else None

    def partitions(self):
        parts = []
        for lun in range(6 if self.memory == "ufs" else 1):
            hdr = self.read_bytes(lun, 1, 1)
            if not hdr or hdr[:8] != b"EFI PART":
                continue
            lba, num, size = struct.unpack("<QII", hdr[72:88])
            tbl = self.read_bytes(lun, lba, (num * size + self.sector - 1) // self.sector) or b""
            for i in range(num):
                e = tbl[i * size:i * size + 128]
                if len(e) < 128 or e[:16] == bytes(16):
                    continue
                first, last = struct.unpack("<QQ", e[32:48])
                name = e[56:128].decode("utf-16le").rstrip("\0")
                parts.append((name, lun, first, last - first + 1))
        return parts


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["gpt", "read", "readall", "readsec", "write", "restore", "erase", "reset"])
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
                sys.exit(f"Phone refused power mode '{a.mode}':\n" + rsp)
        except serial.SerialException:
            pass                                      # phone rebooted and the COM port vanished
        return print(f"Power '{a.mode}' sent.")

    if a.cmd == "readsec":
        if len(a.args) != 4:
            sys.exit("Usage: qedl.py readsec <lun> <start_sector> <count> <file>")
        lun, start, count = map(int, a.args[:3])
        with open(a.args[3], "wb") as f:
            ok = fh.read(lun, start, count, f, progress=True)
        return print(f"{CR}  saved {a.args[3]}" if ok else "Read refused by phone.")

    parts = fh.partitions()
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
            with open(path, "wb") as f:
                fh.read(lun, first, count, f, progress=True)
            print()
    for missing in wanted:
        print("Partition not found:", missing)


if __name__ == "__main__":
    main()
