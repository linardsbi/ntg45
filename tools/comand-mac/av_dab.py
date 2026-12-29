"""The simulated digital receiver behind AVUnit's DAB commands on the HU45 ECE disc.

Three speech services on two ensembles, all invented. Nothing is broadcast, received or
played. No guest access. A command from the unit returns the sub CPU events a receiver would
send, each as (event code, data), like the tuner's. The layouts come from AVUnit's own
decoders, and only the messages it was seen to send are answered.
"""

import struct
from datetime import timedelta

from machine import GuestError
from tuner import SOUND_CHANGED

# Service id to label. With none stored, AVUnit asks for service 1 on the first frequency.
SERVICES = {1: b"ALFA", 0x4ABC: b"BETA", 0x6B1B: b"CORA"}
EAST = 0x3111, b"LAB EAST", b"5A", 174928  # id, label, channel, kHz
WEST = 0x3222, b"LAB WEST", b"12B", 225648
# Where each service is received, in the order of the receiver's list. AVUnit shows one
# station for each service, and Autostore stores each place.
TUNINGS = ((1, EAST), (0x4ABC, EAST), (0x6B1B, WEST), (1, WEST))
_PRESET_LABELS = {(1, WEST): b"ALFA WEST"}  # tells the two places of ALFA apart
# Sent at boot, on selecting DAB and by the Station fix checkbox. Its last byte is 0 while
# the box is ticked.
QUERY = bytes((0x7F, 0x43, 0, 0x0C, 0x28, 2, 1, 1))
_AUTOSTORE = bytes((1, 10))
_GUIDE = bytes.fromhex("7f43010c410201")  # its last byte is 1 on opening and 2 on closing
_PROGRAMMES = bytes.fromhex("7f43010c400104")  # followed by a service id


def check(ok, what):
    if not ok:
        raise GuestError("digital receiver: " + what)


def _text(value):
    return b"\x01" + value + b"\0"


def _reply(query):
    return 0x9C85, query[:5] + b"\x0c" + query[6:]


def _report(code, function, body, operation=0x0C):
    header = struct.pack(">BHBBHBB", 127, len(body), 0x43, 0, function, operation, len(body))
    return code, header + body


def _part(tag, function, body):
    """One of the three reports that describe a service."""
    header = struct.pack(">BBBHBB3x", tag, 0x43, 0, function, 0x0C, 3 + len(body))
    return 0x9B82, header + body


class Receiver:
    """The services it can receive and the one it was last asked for. Without services it is a
    fitted receiver with nothing to receive."""

    def __init__(self, services=SERVICES):
        self.services = services
        self.tunings = tuple(place for place in TUNINGS if place[0] in services)
        self.service, self.ensemble = 1, EAST  # as last reported
        self.clock = None  # returns the unit's local time, for the programme guide
        self.following = 1  # 0 while Station fix is ticked
        # (command, data size): method(data), for requests made while DAB is selected.
        self.commands = {
            (0x9B09, 10): self._tune,
            (0x9B0B, 2): self._autostore,
            (0x9B0C, 1): self._confirmation,  # of the stored list
            (0x9C0D, 1): self._confirmation,  # of the Info text
            (0x9C0E, 11): self._programmes,
            (0x9C0F, 8): self._guide,
        }

    def select(self, state):
        """What follows the state event. Moving the sound to the receiver makes the unit ask
        for a service. With nothing to receive, three empty service reports and the reply to
        the query leave it without one."""
        if self.services:
            return [(SOUND_CHANGED, state + bytes(2))]
        events = [
            (0x9B82, struct.pack(">BBBHBB", 0, 0x43, 0, function, 0x0C, 1) + bytes(25))
            for function in (0x0213, 0x0210, 0x0211)
        ]
        return [*events, _reply(QUERY[:7] + bytes((self.following,)))]

    def catalogue(self):
        """The data of the event that lists the services, else None."""
        if not self.services:
            return None
        body = bytes(3) + b"".join(
            struct.pack(">HHBIBH", number, ensemble[0], 0, service, 1, 0xFF00)
            + _text(self.services[service])
            + bytes(11)
            for number, (service, ensemble) in enumerate(self.tunings, 1)
        )
        length = len(body)
        header = struct.pack("<IHBBHHBBHH", 0, 0, 0x43, 0, 0x510, 0, 0x0C, 0, length, length)
        return bytes(12) + header + body

    def query(self, data):
        """The Station fix checkbox changes the last byte."""
        check(data[:7] == QUERY[:7] and data[7] in (0, 1), f"query {data.hex()}")
        self.following = data[7]
        return [_reply(data)]

    def info(self):
        """The text of the service in use, asked for on opening Info."""
        label = self.services.get(self.service)
        if not label:
            return []
        body = bytes(5) + struct.pack(">I", self.service) + _text(label + b" INFORMATION")
        return [_report(0x9C8D, 0xC29, body)]

    def _reports(self, service, ensemble):
        """Receive `service` there: the three reports that describe it."""
        self.service, self.ensemble = service, ensemble
        number, label = self.tunings.index((service, ensemble)) + 1, self.services[service]
        ensemble_id, name, channel, khz = ensemble
        return [
            _part(
                1,
                0x0213,
                struct.pack(">HHBBI3xBB", number, ensemble_id, 0, 0, service, 1, 0)
                + _text(channel)
                + struct.pack(">IB", khz, 2),
            ),
            _part(
                2,
                0x0210,
                struct.pack(">HHBBH", number, ensemble_id, 0, 1, 0xFF00) + _text(name),
            ),
            _part(
                3,
                0x0211,
                struct.pack(">HIBH", number, service, 0, 0xFF00) + _text(label) + bytes(11),
            ),
        ]

    def _tune(self, data):
        operation, mode, khz, service = struct.unpack(">BBII", data)
        check(operation == 1 and mode in (0, 1), f"tune {data.hex()}")
        places = {ensemble[3]: ensemble for known, ensemble in self.tunings if known == service}
        # A preset names its frequency. The station list and the dial name a new service with
        # the old frequency, which will do for a service in one place.
        check(
            khz in places or (len(places) == 1 and khz == self.ensemble[3]), f"tune {data.hex()}"
        )
        ensemble = places.get(khz) or next(iter(places.values()))
        return [*self._reports(service, ensemble), (0x9B89, bytes(1))]  # tuned

    def _autostore(self, data):
        check(data == _AUTOSTORE and self.services, f"autostore {data.hex()}")
        body = struct.pack(">HB", 0, len(self.tunings)) + b"".join(
            struct.pack(">IIBH", ensemble[3], service, 1, 0xF000)
            + _text(_PRESET_LABELS.get((service, ensemble), self.services[service]))
            + bytes(1)
            for service, ensemble in self.tunings
        )
        # AVUnit shows the first entry without asking to tune it, so it is received.
        return [_report(0x9B8B, 0xC20, body, 0x0D), *self._reports(*self.tunings[0])]

    def _confirmation(self, data):
        check(data == bytes(1), f"confirmation {data.hex()}")
        return []

    def _guide(self, data):
        check(data[:7] == _GUIDE and data[7] in (1, 2), f"guide {data.hex()}")
        return [(0x9C8F, data[:5] + b"\x0c" + data[6:])]

    def _programmes(self, data):
        """The programmes of this half hour and the next, by the unit's clock."""
        check(data[:7] == _PROGRAMMES, f"programme query {data.hex()}")
        service = struct.unpack(">I", data[7:])[0]
        check(service in self.services, f"programmes of {service:#x}")
        label = self.services[service]
        now = self.clock()
        first = now.replace(minute=now.minute // 30 * 30)
        a, b, c = (bytes.fromhex(f"{first + timedelta(minutes=m):%H%M}") for m in (0, 30, 60))
        body = _text(b"NOW " + label) + a + b + bytes(1) + _text(b"NEXT " + label) + b + c
        return [(0x9C8E, struct.pack(">BBBHBB", 127, 0x43, 1, 0xC40, 0x0C, len(body)) + body)]
