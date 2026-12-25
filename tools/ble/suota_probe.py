import argparse, struct, asyncio
from bleak import BleakScanner, BleakClient

MEM_DEV   = "8082caa8-41a6-4021-91c6-56f9b954cc34"
MEM_INFO  = "6c53db25-47a1-45fe-a022-7c92fb334fd4"
SERV_STAT = "5f78df94-798c-46f5-990a-b3eb6a065c88"
VERSION   = "64b4e8b5-0de5-401b-a21d-acc8db3b913a"
PD_SIZE   = "42c3dfdd-77be-4d9c-8454-8f875267fb3b"
MTU       = "b7de1eea-823d-43bb-a3af-c4903dfce23c"
FEF5      = "0000fef5-0000-1000-8000-00805f9b34fb"
STAT={1:"SRV_STARTED",2:"CMP_OK",3:"SRV_EXIT",4:"CRC_ERR",5:"PATCH_LEN_ERR",6:"EXT_MEM_WRITE_ERR",
      7:"INT_MEM_ERR",8:"INVAL_MEM_TYPE",9:"APP_ERROR",0x10:"IMG_STARTED(ready)",0x11:"INVAL_IMG_BANK",
      0x12:"INVAL_IMG_HDR",0x13:"INVAL_IMG_SIZE",0x14:"INVAL_PRODUCT_HDR",0x15:"SAME_IMG_ERR",0x16:"EXT_MEM_READ_ERR"}

async def rd(c,uuid,name):
    try: v=await c.read_gatt_char(uuid); print(f"  READ {name:12}= {v.hex()} ({list(v)})")
    except Exception as e: print(f"  READ {name:12}FAILED: {e}")

async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--address", required=True, help="MAC, or the CoreBluetooth UUID on macOS")
    a = ap.parse_args()
    # returns as soon as it is seen; 30 s covers several 5 s advert intervals
    dev=await BleakScanner.find_device_by_address(a.address, timeout=30.0)
    if not dev: print("NOT FOUND"); return
    print("connecting",repr(dev.name),dev.address)
    async with BleakClient(dev, timeout=30.0) as c:
        print("connected:",c.is_connected)
        svc=next((s for s in c.services if s.uuid.lower()==FEF5),None)
        print("SUOTA service 0xFEF5 present:",bool(svc))
        if svc:
            for ch in svc.characteristics:
                print(f"  char {ch.uuid}  props={','.join(ch.properties)}")
        print("--- reads (unauthenticated) ---")
        await rd(c,VERSION,"VERSION"); await rd(c,PD_SIZE,"PD_CHAR_SIZE")
        await rd(c,MTU,"MTU"); await rd(c,MEM_INFO,"MEM_INFO"); await rd(c,SERV_STAT,"SERV_STATUS")
        notes=[]
        def cb(_,d): notes.append(bytes(d)); print(f"  >>> SERV_STATUS notify: {bytes(d).hex()} = {STAT.get(d[0],hex(d[0]))}")
        await c.start_notify(SERV_STAT,cb)
        print("--- SAFE write test: MEM_DEV = 0x13000000 (SPI flash, arm only; NO patch data) ---")
        try:
            await c.write_gatt_char(MEM_DEV, struct.pack("<I",0x13000000), response=True)
            print("  WRITE MEM_DEV accepted (no ATT error) -> write path NOT auth-gated")
        except Exception as e:
            print(f"  WRITE MEM_DEV REJECTED: {type(e).__name__}: {e}  -> possibly auth-gated")
        await asyncio.sleep(2.5)
        print("--- clean exit: MEM_DEV = 0xFF000000 (SERVICE_EXIT) ---")
        try:
            await c.write_gatt_char(MEM_DEV, struct.pack("<I",0xFF000000), response=True)
        except Exception as e: print("  exit write err:",e)
        await asyncio.sleep(1.5)
        await c.stop_notify(SERV_STAT)
        ok=any(n and n[0] in (0x01,0x10) for n in notes)
        print("VERDICT:", "SUOTA OPEN — write accepted, receiver ready (no Mi Home token)" if ok else "see notifications above")
asyncio.run(main())
