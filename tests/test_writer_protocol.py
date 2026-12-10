import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.client import parse_headers
import importlib.util
import json
from pathlib import Path
import select
import socket
import struct
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location('switch_account', Path(__file__).parents[1] / 'assets/switch_account.py')
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


def read_request(stream):
    first, length = stream.read(2)
    if first != 0x81 or not length & 0x80:
        raise AssertionError('Expected a masked WebSocket text frame')
    length &= 0x7f
    if length == 126:
        length = struct.unpack('!H', stream.read(2))[0]
    mask = stream.read(4)
    data = stream.read(length)
    return json.loads(bytes(value ^ mask[index % 4] for index, value in enumerate(data)))


def frame(payload):
    length = bytes([len(payload)]) if len(payload) < 126 else b'\x7e' + struct.pack('!H', len(payload))
    return b'\x81' + length + payload


class WriterProtocolTests(unittest.TestCase):
    def probe(self, respond, valid_upgrade=True, timeout=1, *, peer_proofs=None):
        account_read_received = Event()
        check_peer = Mock(return_value=(124, 1), side_effect=peer_proofs)
        bound_channels = []

        def verify_peer(channel, peer_home):
            self.assertEqual(Path(peer_home).resolve(), (home / '.codex').resolve())
            self.assertEqual(Path(channel.getpeername()).resolve(), path.resolve())
            self.assertEqual(account_read_received.is_set(), bool(bound_channels))
            bound_channels.append(channel)
            return check_peer()

        def serve(listener):
            channel, _ = listener.accept()
            with channel, channel.makefile('rb') as stream:
                channel.settimeout(3)
                if peer_proofs and isinstance(peer_proofs[0], Exception):
                    self.assertEqual(stream.read(1), b'', 'An unverified peer received protocol traffic')
                    return
                self.assertEqual(stream.readline().split()[::2], [b'GET', b'HTTP/1.1'])
                headers = parse_headers(stream)
                self.assertEqual(headers['Upgrade'].lower(), 'websocket')
                self.assertEqual(headers['Connection'].lower(), 'upgrade')
                self.assertEqual(headers['Sec-WebSocket-Version'], '13')
                key = headers['Sec-WebSocket-Key']
                self.assertEqual(len(base64.b64decode(key, validate=True)), 16)
                accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest())
                channel.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                                b'Sec-WebSocket-Accept: ' + (accept if valid_upgrade else b'incorrect') + b'\r\n\r\n')
                if valid_upgrade:
                    initialize = read_request(stream)
                    self.assertEqual(initialize['method'], 'initialize')
                    self.assertIs(initialize['params']['capabilities']['experimentalApi'], True)
                    channel.sendall(frame(json.dumps({'id': initialize['id'], 'result': {}}).encode()))
                    self.assertEqual(read_request(stream)['method'], 'initialized')
                    request = read_request(stream)
                    self.assertEqual(request['method'], 'account/read')
                    self.assertEqual(request['params'], {'refreshToken': False})
                    account_read_received.set()
                    respond(channel, request['id'])
                self.assertEqual(stream.read(1), b'', 'Unexpected additional traffic to the writer')

        with TemporaryDirectory(dir='/tmp') as directory, socket.socket(socket.AF_UNIX) as listener:
            home = Path(directory)
            path = home / '.codex/app-server-control/app-server-control.sock'
            path.parent.mkdir(parents=True)
            listener.bind(str(path))
            listener.listen(1)
            listener.settimeout(3)
            with ThreadPoolExecutor(max_workers=1) as pool, patch.object(Path, 'home', return_value=home), \
                 patch.object(helper, 'WRITER_CHECK_TIMEOUT', timeout), \
                 patch.object(helper, 'managed_peer_identity', side_effect=verify_peer):
                server = pool.submit(serve, listener)
                result = helper.read_writer_identity()
                server.result(timeout=4)
                self.assertFalse(select.select([listener], [], [], 0)[0], 'The probe opened a second connection')
                if result is not None or peer_proofs is not None:
                    self.assertEqual(len(bound_channels), len(peer_proofs) if peer_proofs is not None else 2)
                if len(bound_channels) == 2:
                    self.assertIs(bound_channels[0], bound_channels[1])
                return result

    def test_reads_exact_user_and_effective_workspace_from_running_socket(self):
        def respond(channel, request_id):
            account = {'account': {'type': 'chatgpt', 'email': 'same@example.invalid'},
                       'userId': 'user-one', 'workspaceRouting': {'chatgptAccountId': 'workspace-two'}}
            channel.sendall(frame(b'{"method":"account/updated","params":{}}') +
                            frame(json.dumps({'id': request_id, 'result': account}).encode()))

        self.assertEqual(self.probe(respond), helper.workspace_identity('user-one', 'workspace-two'))

    def test_unmanaged_peer_is_rejected_before_the_handshake(self):
        for error in (ValueError('Peer is not the managed writer'), OSError('Cannot identify peer')):
            with self.subTest(error=error):
                self.assertIsNone(self.probe(None, peer_proofs=(error,)))

    def test_changed_peer_proof_disqualifies_valid_account_reply(self):
        def respond(channel, request_id):
            account = {'account': {'type': 'chatgpt'}, 'userId': 'user-one',
                       'workspaceRouting': {'chatgptAccountId': 'workspace-two'}}
            channel.sendall(frame(json.dumps({'id': request_id, 'result': account}).encode()))

        self.assertIsNone(self.probe(respond, peer_proofs=((124, 1), (124, 2))))

    def test_incomplete_or_malformed_account_reply_is_unknown(self):
        chatgpt = {'type': 'chatgpt'}
        replies = [
            {'result': {'account': chatgpt, 'userId': 'user-one', 'workspaceRouting': None}},
            {'result': {'account': chatgpt, 'workspaceRouting': {'chatgptAccountId': 'workspace-one'}}},
            {'result': {'account': chatgpt, 'userId': 'user-one', 'workspaceRouting': 'workspace-one'}},
            {'result': {'account': None, 'userId': 'user-one', 'workspaceRouting': {'chatgptAccountId': 'workspace-one'}}},
            {'error': {'code': -32601, 'message': 'Unsupported'}},
            {'error': {'code': -32601, 'message': 'Unsupported'},
             'result': {'account': chatgpt, 'userId': 'user-one', 'workspaceRouting': {'chatgptAccountId': 'workspace-one'}}},
        ]
        for reply in replies:
            with self.subTest(reply=reply):
                def respond(channel, request_id):
                    channel.sendall(frame(json.dumps({'id': request_id, **reply}).encode()))

                self.assertIsNone(self.probe(respond))
        self.assertIsNone(self.probe(lambda channel, _: channel.sendall(frame(b'invalid JSON'))))

    def test_invalid_handshake_is_unknown_before_any_rpc(self):
        self.assertIsNone(self.probe(None, valid_upgrade=False))

    def test_silent_writer_is_unknown_after_timeout(self):
        self.assertIsNone(self.probe(lambda channel, request_id: None, timeout=0.15))

    def test_rejects_a_socket_in_a_writable_directory_before_connecting(self):
        with TemporaryDirectory(dir='/tmp') as directory, socket.socket(socket.AF_UNIX) as listener:
            home = Path(directory)
            path = home / '.codex/app-server-control/app-server-control.sock'
            path.parent.mkdir(parents=True)
            path.parent.chmod(0o777)
            listener.bind(str(path))
            with patch.object(Path, 'home', return_value=home), patch.object(helper.socket, 'socket') as client:
                self.assertIsNone(helper.read_writer_identity())
                client.assert_not_called()
