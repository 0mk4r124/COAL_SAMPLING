from DEPENDANT.MQTT import MQTT

from datetime import datetime

rfids = ["C80700000000000001F8"]

TOPIC_OUT = "rfid/status"
TOPIC_IN = "manager/rfid"

def main():
    mq = MQTT("RFID_READER")
    mq.subscribe(TOPIC_IN)  

    # session_uid   = f"TEST_{datetime.now().strftime('%Y%m%d%H%M%S')}"
    session_uid = datetime.now().strftime('%Y%m%d%H%M%S')


    payload = {
        "uid" : session_uid,
        "rfids" : list(rfids),
        "timestamp" : datetime.now().isoformat(),
    }
    mq.publish(TOPIC_OUT, payload)


if __name__ == "__main__":
    main()
    