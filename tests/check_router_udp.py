#!/usr/bin/env python3
"""Check the FS150 remote and local UDP outputs with a loopback router and a mock UART."""
import argparse
import configparser
import os
import pty
import select
import socket
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import ExitStack
from pathlib import Path

CONFIG = Path(__file__).resolve().parents[1] / 'onboard/communication/mavlink-router/router.conf'
# MAVLink common message ID: (payload length, CRC extra).
MESSAGES = {0: (9, 50), 30: (28, 39), 31: (32, 246), 32: (28, 185),
            105: (62, 93), 106: (44, 138), 132: (14, 85), 331: (230, 91)}


def frame(msg, seq, sysid=1):
    length, extra = MESSAGES[msg]
    header = bytes((length, 0, 0, seq % 256, sysid, 1)) + msg.to_bytes(3, 'little')
    body = header + seq.to_bytes(4, 'little') + bytes(length - 4)
    crc = 0xffff
    for byte in body + bytes((extra,)):
        tmp = byte ^ (crc & 0xff)
        tmp ^= (tmp << 4) & 0xff
        crc = (crc >> 8) ^ (tmp << 8) ^ (tmp << 3) ^ (tmp >> 4)
    return b'\xfd' + body + crc.to_bytes(2, 'little')


def exercise(binary, root, override):
    config = configparser.ConfigParser()
    config.optionxform = str
    config.read(CONFIG)
    assert config['General'].getint('TcpServerPort') == 5760
    with ExitStack() as stack:
        master, slave = pty.openpty()
        stack.callback(os.close, master)
        stack.callback(os.close, slave)
        config['UartEndpoint uart0']['Device'] = os.ttyname(slave)
        config['General']['TcpServerPort'] = '0'
        clients = {}
        with ExitStack() as reservations:
            for role in ('local', 'remote'):
                reserve = reservations.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
                reserve.bind(('127.0.0.1', 0))
                endpoint = config['UdpEndpoint ' + role + '_mavros']
                expected = ('127.0.0.1', 14561) if role == 'local' else ('0.0.0.0', 14560)
                assert (endpoint['Address'], endpoint.getint('Port')) == expected
                endpoint['Address'], endpoint['Port'] = '127.0.0.1', str(reserve.getsockname()[1])
                clients[role] = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
                clients[role].connect(reserve.getsockname())
        with (root/'router.conf').open('w') as config_file:
            config.write(config_file)
        if override:
            (root/'config.d/rates.conf').write_text('[UdpEndpoint remote_mavros]\nMessageRatesOut=30:15,31:15,32:8\n')
        router = stack.enter_context(subprocess.Popen([binary, '-c', root/'router.conf', '-d', root/'config.d']))
        stack.callback(router.terminate)
        time.sleep(.2)
        assert router.poll() is None, 'router did not start'
        # Register each UDP server peer and verify its heartbeat arrives at the UART.
        for sysid, peer in enumerate(clients.values(), 243):
            marker = frame(0, 1, sysid)
            peer.send(marker)
            assert select.select([master], [], [], 2)[0] and os.read(master, 4096) == marker

        sent, local, remote = Counter(), Counter(), Counter()
        started = time.monotonic()
        for seq in range(200):
            messages = tuple(MESSAGES) if seq % 10 == 0 else (30, 31, 32, 105)
            os.write(master, b''.join(frame(msg, seq) for msg in messages))
            sent.update(messages)
            until = started + (seq+1)*.01 + (.1 if seq == 199 else 0)
            while time.monotonic() < until:
                ready, _, _ = select.select(list(clients.values()), [], [], max(0, until-time.monotonic()))
                for role, dest in [('local', local), ('remote', remote)]:
                    if clients[role] in ready:
                        data = clients[role].recv(2048)
                        if data[5] == 1:
                            dest[int.from_bytes(data[7:10], 'little')] += 1
        assert local == sent, (local, sent)
        assert remote[0] == sent[0] and all(remote[i] == 0 for i in (105, 106, 132, 331)), remote
        elapsed = time.monotonic() - started
        for msg, cap in ((30, 15), (31, 15), (32, 8 if override else 30)):
            assert cap <= remote[msg] <= 1 + cap * elapsed, (msg, remote)
        print('drop-in' if override else 'base', 'local', dict(local), 'remote', dict(remote))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('router', nargs='?', default='mavlink-routerd')
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        (root/'config.d').mkdir()
        binary = parser.parse_args().router
        exercise(binary, root, False)
        exercise(binary, root, True)
