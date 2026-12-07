# qedl

Minimal Qualcomm EDL tool for Windows. It talks to the phone through the **COM port**
(Qualcomm HS-USB QDLoader 9008 driver), so you don't need Zadig or WinUSB.

Tested on a OnePlus 6T (SDM845, UFS).

## Requirements

- Windows with the Qualcomm USB serial driver (the phone shows up as `Qualcomm HS-USB QDLoader 9008 (COMx)`)
- Python 3.10+
- `pip install -r requirements.txt`
- The `Loaders` folder next to `qedl.py`, used to pick the loader automatically by HWID and PK hash.
  It is the git submodule [bkerler/Loaders](https://github.com/bkerler/Loaders). Get it with the code:

  ```
  git clone --recurse-submodules <this repo url>
  ```

  or, in a clone made without it: `git submodule update --init`. Without it, pass `--loader file.bin`.

## Enter EDL mode

Power off the phone, hold **Vol+ and Vol-**, then plug in the USB cable. The screen stays black.

## GUI

```
python gui.py
```

Dark service-tool style window (Tkinter, no extra dependencies):

1. Port, Storage and Loader default to **Auto**: the 9008 port is found when you press CONNECT,
   storage is detected (UFS, then eMMC) and the loader is picked from `Loaders`.
2. **CONNECT** uploads the loader and loads the partition table.
3. Click ☐ to select partitions. Double-click the *File* column to choose an image for writing.
4. Use **Read / Write / Erase selected**, **Restore from folder**, **Flash (rawprogram / patch)**,
   **Read sectors** or the **Power** buttons.

Critical partitions (IMEI, boot chain) are shown in orange. Write and erase ask twice (Yes + type `YES`).

## Command line

```
python qedl.py gpt                                  list partitions
python qedl.py read <partition> [file]              read one partition
python qedl.py readall [dir]                        read all partitions (skips userdata) + flash XML
python qedl.py readsec <lun> <start> <count> <file> read raw sectors (e.g. GPT: 0 0 6)
python qedl.py write <partition> <file>             write and verify a partition
python qedl.py restore [dir]                        write back every <name>.img from readall
python qedl.py erase <partition>                    erase a partition
python qedl.py flash <dir | rawprogram*.xml patch*.xml>  flash QFIL files
python qedl.py reset [--mode off|edl]               reboot, power off or reboot to EDL
```

Options:

| Option | Default | Description |
|---|---|---|
| `--port COM4` | auto-detect | COM port of the 9008 device |
| `--loader file.bin` | auto from `Loaders` | Firehose loader |
| `--memory auto\|ufs\|emmc` | `auto` | Storage type (`auto` tries UFS, then eMMC) |
| `--skip a,b` | `userdata` | Partitions skipped by `readall` and `restore` |

## Examples

```
python qedl.py readall backup
python qedl.py read persist persist.img
python qedl.py write boot_a boot_a.img
python qedl.py restore backup --skip userdata,system_a,system_b
```

## Flash files (QFIL format)

`readall` (and **Read selected** in the GUI) also writes, for every LUN that has a GPT:

| File | Content |
|---|---|
| `rawprogram<N>.xml` | One `<program>` per partition, plus `PrimaryGPT` and `BackupGPT` |
| `patch<N>.xml` | GPT patches (`NUM_DISK_SECTORS`, `CRC32`) so the backup also fits a disk of another size |
| `gpt_main<N>.bin` | Primary GPT (sectors 0 .. end of partition array) |
| `gpt_backup<N>.bin` | Backup GPT (last sectors of the LUN) |

The files are made from the phone's own GPT, so they work with QFIL, `fh_loader`, edl-ng or bkerler/edl.
Partitions that were skipped or not read (e.g. `userdata`) are listed with `filename=""`, so flash tools leave them alone.

## Flash (rawprogram / patch)

```
python qedl.py flash backup                                   rawprogramN.xml + patchN.xml of a folder
python qedl.py flash fw\rawprogram0.xml fw\rawprogram1.xml fw\patch0.xml fw\patch1.xml
```

In the GUI: **Flash (rawprogram / patch)**, choose the firmware (or backup) folder, confirm.
qedl finds `rawprogramN.xml` / `patchN.xml` itself, in the folder or up to two subfolder levels down
(e.g. the downloaded firmware folder → `...\images`, or a backup → `lun0`, `lun4`). If a folder holds two
firmwares, it asks for the right subfolder; if it finds none, it offers to select the XML files by hand.
On the command line a folder works the same way: `python qedl.py flash D:\firmware\lime_...`.

- Every `<program>` with a filename is written. Image files are looked up next to the XML file.
- Android sparse images (e.g. `super.img`) are unpacked on the fly. Images split with `file_sector_offset` are supported.
- Like Qualcomm `fh_loader` (QFIL / MiFlash): `start_sector="NUM_DISK_SECTORS-5."` and `<patch filename="DISK">`
  are sent to the phone as they are, and the phone computes them (the size reported by `getstorageinfo` is not trusted).
- XML files are flashed in number order (`rawprogram0`, `1`, `2` …), patches after all writes.
- UFS: when `xbl` is flashed to LUN 1 (or 2), the boot LUN is set to it (`setbootablestoragedrive`, as MiFlash does).
- If a flash stops halfway, qedl says **FLASH NOT COMPLETE**: the phone will not boot until all files are flashed again.
- **Everything is checked before the first write:** missing files, images bigger than the partition, and
  UFS (4096) / eMMC (512) sector size mismatch.
- With a folder, only `rawprogramN.xml` / `patchN.xml` are used. `rawprogram0_BLANK_GPT.xml`, `WIPE_PARTITIONS`
  and `unsparse` files are only used when you select them yourself.

## Compatibility

- Sahara v2 and v3, UFS and eMMC (`--memory auto` tries UFS, then eMMC, and checks that a GPT is readable).
- Loader is matched by exact HWID + PK hash, then by chip ID + PK hash (generic `xxxxxxxx00000000` loaders).
- Partitions with the same name on several LUNs are called `<name>_lun<N>`; unnamed ones `part<N>`.
- Phones that need vendor authentication (Xiaomi, OPPO, Vivo account auth...) only work with a loader
  that does not require it. qedl tells you when the phone asks for authentication.

## Safety

- `write`, `restore` and `erase` check all files and partitions first, then ask you to type `YES`.
- Every write is read back and compared with the file.
- **Back up before writing**, especially `modemst1`, `modemst2`, `fsg`, `persist` (IMEI and calibration)
  and the boot chain (`xbl`, `abl`, `tz`). These are unique to your phone.
- `test_write.py` is a safe write test: it writes the same data back to `fsc` and compares it.

## Files

| File | Purpose |
|---|---|
| `qedl.py` | The tool (single file) |
| `gui.py` | Graphical interface for `qedl.py` |
| `test_write.py` | Safe write test |
| `requirements.txt` | Python dependencies (`pyserial`) |
| `run.bat` | Starts `gui.py` without a console window |
| `Loaders/` | Firehose loader database: submodule [bkerler/Loaders](https://github.com/bkerler/Loaders) |
