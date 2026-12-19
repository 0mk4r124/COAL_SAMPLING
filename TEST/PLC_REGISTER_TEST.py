from DEPENDANT.SNAP7 import PLCCOMMINCATION
import time

def main():
    plc = PLCCOMMINCATION("192.168.0.1", 24, 23, "REED")
    client = plc.createConnection()

    NUM = 4
    

    while True:

        # val = plc.readIntFromPLC(client, NUM)
        plc.writeIntToPLC(client, NUM, 0)
        # print(f"-- Value : ", val, f" -- {time.time()}")
        time.sleep(1)

if __name__ == "__main__":
    main()
