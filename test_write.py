"""Safe write test: read fsc -> write the SAME data back -> read again -> compare.
The partition content does not change. Shows whether the loader accepts writes.

  python test_write.py [--port COM4] [--part fsc]
"""
import argparse, os, sys, time
import serial.tools.list_ports
import qedl

ap = argparse.ArgumentParser()
ap.add_argument("--port")
ap.add_argument("--part", default="fsc")
a = ap.parse_args()

port = a.port or next((c.device for c in serial.tools.list_ports.comports()
                       if c.vid == 0x05C6 and c.pid == 0x9008), None)
if not port:
    sys.exit("No Qualcomm HS-USB QDLoader 9008 COM port found.")

fh = qedl.Firehose(qedl.connect(port, None), "ufs")
found = [p for p in fh.partitions() if p[0] == a.part]
if not found:
    sys.exit("Partition not found: " + a.part)
_, lun, first, count = found[0]
size = count * fh.sector

# 1) read original and keep a backup file
backup = f"{a.part}_backup_{time.strftime('%Y%m%d_%H%M%S')}.img"
before = fh.read_bytes(lun, first, count)
if not before or len(before) != size:
    sys.exit("1) Read failed, nothing written.")
open(backup, "wb").write(before)
print(f"1) Read {a.part}: {size} bytes (LUN {lun}), backup saved: {backup}")

# 2) write the same data back
if input(f"2) Write the same data back to {a.part}? Type YES: ") != "YES":
    sys.exit("Cancelled, nothing written.")
fh.write(lun, first, count, backup)
print("2) Write ACK received.")

# 3) read again and compare
after = fh.read_bytes(lun, first, count)
if after == before:
    print("3) Read back identical -> WRITE WORKS on this phone/loader.")
else:
    print("3) MISMATCH! Restore with:")
    print(f"   python qedl.py write {a.part} {backup}")
