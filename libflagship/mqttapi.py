import paho.mqtt.client as mqtt
import paho.mqtt
import logging as log
import ssl
import json
import uuid
from datetime import datetime, timedelta

from libflagship import ROOT_DIR
from libflagship.mqtt import MqttMsg, MqttPktType


def _is_type(obj, msgtype):
    """True for a JSON object (dict) whose commandType is msgtype."""
    return isinstance(obj, dict) and obj.get("commandType") == msgtype


class AnkerMQTTBaseClient:

    def __init__(self, printersn, mqtt, key, guid=None):
        self._mqtt = mqtt
        self._printersn = printersn
        self._key = key
        self._mqtt.on_connect    = self._on_connect
        self._mqtt.on_disconnect = self._on_disconnect
        self._mqtt.on_message    = self._on_message
        self._mqtt.on_publish    = self.on_publish
        self._queue = []
        self._guid = guid or str(uuid.uuid4())
        self._connected = False

    # internal function
    def _on_connect(self, client, userdata, flags, rc):
        if rc != 0:
            raise IOError(f"could not connect: rc={rc} ({paho.mqtt.client.error_string(rc)})")
        mqtt = self._mqtt
        mqtt.subscribe(f"/phone/maker/{self.sn}/notice")
        mqtt.subscribe(f"/phone/maker/{self.sn}/command/reply")
        mqtt.subscribe(f"/phone/maker/{self.sn}/query/reply")
        self._connected = True
        self.on_connect(client, userdata, flags)

    # internal function
    def _on_disconnect(self, client, userdata, rc):
        self._connected = False

    # public api: override in subclass (if needed)
    def on_connect(self, client, userdata, flags):
        log.info("Connected to mqtt")

    # public api: override in subclass (if needed)
    def on_publish(self, client, userdata, result):
        pass

    # internal function
    def _on_message(self, client, userdata, msg):
        try:
            pkt, tail = MqttMsg.parse(msg.payload, key=self._key)
        except Exception as E:
            hexStr =' '.join([f'0x{byte:02x}' for byte in msg.payload])
            log.error(f"Failed to decode mqtt message\n Exception: {E}\n Message : {hexStr}")
            return

        try:
            data = json.loads(pkt.data)
        except (ValueError, TypeError) as E:
            log.error(f"Ignoring mqtt message that is not JSON: {E}")
            return
        if isinstance(data, list):
            self._queue.append((msg, data))
        else:
            self._queue.append((msg, [data]))

        if tail:
            log.warning(f"UNPARSED TAIL DATA: {tail}")

        self.on_message(client, userdata, msg, pkt, tail)

    # public api: override in subclass (if needed)
    def on_message(self, client, userdata, msg, pkt, tail):
        pass

    @classmethod
    def login(cls, printersn, username, password, key, ca_certs=None, verify=True, ca_cert=None):
        client = mqtt.Client()
        if ca_cert is None:
            ca_cert = ca_certs

        if verify:
            if ca_cert is None:
                ca_cert = ROOT_DIR / "ssl/ankermake-mqtt.crt"
            context = ssl.create_default_context(cafile=str(ca_cert))
            client.tls_set_context(context)
        else:
            client.tls_set(cert_reqs=ssl.CERT_NONE)

        client.tls_insecure_set(not verify)
        client.username_pw_set(username, password)

        return cls(printersn, client, key)

    def _loop(self, timeout):
        """Run one paho network iteration; raise if the connection is gone.

        paho's loop() reports a dropped connection through its return code
        and returns immediately, so ignoring it turns every caller's wait
        loop into a busy spin that never notices the disconnect.
        """
        rc = self._mqtt.loop(timeout=timeout)
        if rc not in (None, mqtt.MQTT_ERR_SUCCESS):
            self._connected = False
            raise ConnectionResetError(f"MQTT connection lost (rc={rc}: {mqtt.error_string(rc)})")

    def connect(self, server, port=8789, timeout=60):
        self._mqtt.connect(server, port, timeout)

        start = datetime.now()
        end = start + timedelta(seconds=timeout)

        while datetime.now() < end:
            timeout = (end - datetime.now()).total_seconds()
            self._loop(timeout=timeout)
            if self._connected:
                return

        raise IOError("Timeout while connecting to mqtt server")

    @property
    def sn(self):
        return self._printersn

    def send_raw(self, topic, msg):
        payload = msg.pack(key=self._key)
        self._mqtt.publish(topic, payload=payload)

    @staticmethod
    def make_mqtt_pkt(guid, data, packet_type=MqttPktType.Single, packet_num=0):
        return MqttMsg(
            size=0, # fixed by .pack()
            m3=5,
            m4=1,
            m5=2,
            m6=5,
            m7=ord('F'),
            packet_type=MqttPktType.Single,
            packet_num=0,
            time=0,
            device_guid=guid,
            padding=b'\x00' * 11,
            data=data,
        )

    def send(self, topic, msg):
        payload = self.make_mqtt_pkt(self._guid, json.dumps(msg).encode())
        log.debug(f"Sending mqtt command on [{topic}]: {payload}")
        return self.send_raw(topic, payload)

    def query(self, msg):
        return self.send(f"/device/maker/{self.sn}/query", msg)

    def command(self, msg):
        return self.send(f"/device/maker/{self.sn}/command", msg)

    def subscribe_device_topics(self, wildcard=False):
        """Also listen to app-to-printer topics when broker ACLs permit it."""
        topics = [
            f"/device/maker/{self.sn}/command",
            f"/device/maker/{self.sn}/query",
        ]
        if wildcard:
            topics.append(f"/device/maker/{self.sn}/#")

        for topic in topics:
            self._mqtt.subscribe(topic)
        return topics

    def disconnect(self):
        """Send MQTT DISCONNECT and close the connection to the broker."""
        self._connected = False
        self._mqtt.disconnect()

    def loop(self):
        self._mqtt.loop_forever()

    def fetch(self, timeout=1.0):
        self._loop(timeout=timeout)
        return self.clear_queue()

    def fetchloop(self):
        while True:
            self._loop(timeout=1.0)
            yield from self.clear_queue()

    def clear_queue(self):
        res = self._queue[:]
        self._queue.clear()
        return res

    def await_response(self, msgtype, timeout=10):
        msgtype = int(msgtype)
        start = datetime.now()
        end = start + timedelta(seconds=timeout)

        while datetime.now() < end:
            timeout = (end - datetime.now()).total_seconds()
            self._loop(timeout=timeout)
            for _, body in self.clear_queue():
                for obj in body:
                    if _is_type(obj, msgtype):
                        return obj

        return None

    def await_responses(self, msgtype, timeout=10, collect_window=3.0):
        """Collect ALL matching MQTT responses within a time window.

        Waits up to `timeout` seconds for the first matching message, then
        keeps listening for `collect_window` more seconds to catch any
        follow-up packets the firmware may send for long GCode responses.

        Returns a list of matching response objects (may be empty).
        """
        msgtype = int(msgtype)
        results = []

        # Phase 1: wait for first response
        end = datetime.now() + timedelta(seconds=timeout)
        while datetime.now() < end:
            self._loop(timeout=min(0.1, (end - datetime.now()).total_seconds()))
            for _, body in self.clear_queue():
                for obj in body:
                    if _is_type(obj, msgtype):
                        results.append(obj)
            if results:
                break

        if not results:
            return results

        # Phase 2: keep collecting for collect_window seconds
        window_end = datetime.now() + timedelta(seconds=collect_window)
        while datetime.now() < window_end:
            self._loop(timeout=min(0.1, (window_end - datetime.now()).total_seconds()))
            for _, body in self.clear_queue():
                for obj in body:
                    if _is_type(obj, msgtype):
                        results.append(obj)

        return results
