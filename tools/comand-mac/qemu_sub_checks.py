"""Silent navigation control checks at the SUB serial boundary."""

from unittest.mock import Mock

from qemu_sub import Sub, packet


def check():
    sub = Sub()

    def route(value, active, gain):
        flags = bytes((0, 0, value, 0, 0, 0))
        assert sub.command(0x9504, flags) == [(0x9584, flags)]
        assert sub.navigation_active == active and sub.navigation_gain == gain

    route(0x40, False, 1)
    route(0x61, True, 726 / 2048)
    wire = Mock()
    wire.recv.return_value = packet(0x0301, 23, bytes(range(18)))
    sub.receive(wire)
    wire.sendall.assert_called_once_with(packet(0x0382, 23, bytes(2) + bytes(range(2, 18))))
    assert sub.navigation_gain == 726 / 2048
    sub.av.amplifier.attenuation = 40
    route(0x41, True, 726 / 2048)  # Hold through this prompt.
    route(0, False, 1)
    route(0x41, True, 1)  # No reduction when the program is already quiet.
    sub.av.amplifier.attenuation = 0
    sub.navigation_attenuation = 85
    route(0x41, True, 0)
    route(1, True, 1)
    route(0, False, 1)
    assert sub.command(0x9504, b"\xff" * 4) == [(0x9584, bytes((5, 5, 0x75, 5, 0, 0)))]


if __name__ == "__main__":
    check()
